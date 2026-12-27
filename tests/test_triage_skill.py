"""The texts that a session follows when the owner says "do the triage" (contrib/*/kb-triage):
each command in them exists, with its options, and so does each file that the install step links."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import typer
import yaml
from fastmcp import Client

from kbcli import batch_files
from kbcli.main import app
from kbcore import review_batch, review_list
from kbcore.config import settings
from kbmcp.server import mcp

REPO = Path(__file__).resolve().parents[1]
CLAUDE = REPO / "contrib/claude/kb-triage/SKILL.md"
CODEX = REPO / "contrib/codex/kb-triage/SKILL.md"
JUDGE = REPO / "contrib/claude/kb-triage/kb-judge.md"
INSTALL = REPO / "docs/INSTALL.md"

REVIEW = typer.main.get_command(app).commands["review"].commands


def _front_matter(path: Path) -> dict[str, str]:
    head = re.match(r"---\n(.*?)\n---\n", path.read_text("utf-8"), re.S).group(1)
    return yaml.safe_load(head)


def _options(command: str) -> set[str]:
    return {opt for param in REVIEW[command].params for opt in param.opts}


@pytest.mark.parametrize("path", [CLAUDE, CODEX], ids=["claude", "codex"])
def test_every_command_in_the_skill_can_be_run(path):
    text = path.read_text("utf-8")
    commands = re.findall(r"kb review ([a-z][a-z-]*)([^`\n]*)", text)
    single = {"reject"} if path == CLAUDE else set()  # Codex settles no single note
    assert {name for name, _rest in commands} == single | {
        "batch",
        "verdicts",
        "batches",
        "list",
        "promote",
        "undo-auto",
    }
    for name, rest in commands:
        assert set(re.findall(r"--[a-z][a-z-]*", rest)) <= _options(name), f"kb review {name}{rest}"
    # an option that stands alone belongs to the batch, or to the verdicts
    alone = set(re.findall(r"`(--[a-z][a-z-]*)[^`]*`", text)) - {"--directory"}
    assert alone <= _options("batch") | _options("verdicts")
    for option, known in (
        ("--for", review_batch.READERS),
        ("--order", review_batch.ORDERS),
        ("--show", review_list.SHOWS),
    ):
        assert set(re.findall(rf"{option} ([a-z]+)", text)) <= set(known)


def test_the_tools_for_another_machine_exist():
    async def listed() -> dict[str, set[str]]:
        async with Client(mcp) as client:
            return {t.name: set(t.inputSchema["properties"]) for t in await client.list_tools()}

    tools = asyncio.run(listed())
    calls = re.findall(r"`(kb_[a-z_]+)\(([^`]*)\)`", CLAUDE.read_text("utf-8"))
    assert len(calls) == 4
    for name, args in calls:
        assert set(re.findall(r"(\w+)=", args)) <= tools[name]


@pytest.mark.parametrize("path", [CLAUDE, CODEX], ids=["claude", "codex"])
def test_the_skill_is_found_by_the_words_of_the_owner(path):
    head = _front_matter(path)
    assert set(head) == {"name", "description"} and head["name"] == path.parent.name
    assert '"do the triage"' in head["description"]
    text = path.read_text("utf-8")
    for heading in ("At the end, in plain words", "Stop in the middle, and go on another day"):
        assert f"## {heading}\n" in text
    # what the command says when it goes on with an old batch, and when none is left
    assert '"it is judged"' in text and "nothing to judge" in text


@pytest.mark.parametrize("path", [CLAUDE, CODEX], ids=["claude", "codex"])
def test_all_of_it_is_one_go_with_one_question(path):
    """The owner, 27 December 2026: "all in one go with one question"."""
    text = path.read_text("utf-8")
    assert "\n## All in one go\n" in text and "**Ask the user one question**" in text
    assert re.search(r"kb review batch( --for codex)? --all`\*\*", text)
    assert re.search(r"kb review verdicts --all( --for codex)? --by (sonnet|codex)`\*\*", text)
    assert "cut off, run the very same one again" in text and "no answer that comes later" in text
    assert "go on without it" in text, "one judge that fails does not stop the others"
    assert "--apply --check WORD" in text and "`--refuse`" in text
    assert "what share of the places the batches freed" in text
    assert "three batches" not in text and "every batch, also after" not in text


def test_a_yes_confirms_only_the_notes_that_the_question_named():
    """Only the owner confirms a note (PLAN.md §1). Taking notes out is another matter."""
    text = " ".join(CLAUDE.read_text("utf-8").split())
    assert "a yes counts only for what the question names" in text
    assert "`kb review promote NUMBER` for each note to confirm" in text
    assert "**Take the notes out, confirm none:**" in text
    assert "The judge's word is not enough" in text


def test_the_filter_is_taught_with_commands_that_exist():
    lasting = typer.main.get_command(app).commands["lasting"].commands
    commands = re.findall(r"kb lasting ([a-z]+)([^`\n]*)", CLAUDE.read_text("utf-8"))
    assert {name for name, _rest in commands} == {"show", "learn"}
    for name, rest in commands:
        known = {opt for param in lasting[name].params for opt in param.opts}
        assert set(re.findall(r"--[a-z]+", rest)) <= known


def test_the_judge_may_read_and_write_and_no_more():
    head = _front_matter(JUDGE)
    assert head["tools"] == "Read, Write" and head["model"] == "sonnet"
    assert f"`{head['name']}`" in CLAUDE.read_text("utf-8") and JUDGE.stem == head["name"]


def test_the_judge_can_write_nothing_but_an_answer(tmp_path, monkeypatch):
    """Claude Code runs this command before each Write, and only the exit code 2 stops it."""
    (guard,) = _front_matter(JUDGE)["hooks"]["PreToolUse"]
    (hook,) = guard["hooks"]
    assert guard["matcher"] == "Write" and hook["type"] == "command"
    monkeypatch.setattr(settings, "kb_state_dir", tmp_path)
    text, answer, refused = batch_files.paths(batch_files.folder(), "7f3a12")

    def write(path: Path | str) -> str:
        return json.dumps({"tool_input": {"file_path": str(path), "content": str(answer)}})

    def stopped(call: str, programs: str = os.environ["PATH"]) -> bool:
        command = ["/bin/sh", "-c", hook["command"]]
        run = subprocess.run(command, input=call, text=True, check=False, env={"PATH": programs})
        assert run.returncode in (0, 2)
        return run.returncode == 2

    assert not stopped(write(answer))
    for path in (text, refused, f"{answer}.sh", tmp_path / ".bashrc"):
        assert stopped(write(path)), path
    assert stopped("no JSON, as if the format had changed")
    assert stopped(write(answer), programs=str(tmp_path)), "without python3 it cannot tell"


def test_codex_is_told_to_ask_for_its_own_projects_only():
    text = CODEX.read_text("utf-8")
    batches = re.findall(r"kb review batch(?![a-z])([^`\n]*)", text)
    assert batches and all(rest.startswith(" --for codex") for rest in batches)


def test_codex_stops_when_the_separate_judge_fails():
    text = CODEX.read_text("utf-8")
    assert "stop and tell the user that the separate judge failed" in text
    assert "Never read the text" in text and "judge the notes yourself" not in text
    assert not re.search(r"kb review verdicts -(?!-)", text), "no answer typed into the command"


def test_the_install_step_links_what_is_there():
    linked = re.findall(
        r"^ln -sfn ~/kb/repo/(\S+) ~/\.(claude|codex)/(\S+)$", INSTALL.read_text(), re.M
    )
    assert [(owner, target) for _path, owner, target in linked] == [
        ("claude", "skills/kb-triage"),
        ("claude", "agents/kb-judge.md"),
        ("codex", "skills/kb-triage"),
    ]
    for path, _owner, target in linked:
        assert (REPO / path).exists() and Path(path).name == Path(target).name


def test_the_install_step_allows_no_command_that_confirms_a_note():
    rules = re.findall(r'^"Bash\((.*) \*\)",?$', INSTALL.read_text("utf-8"), re.M)
    assert rules == [
        f"uv run --directory ~/kb/repo kb review {name}" for name in ("batch", "verdicts")
    ]
    assert all(rule.rpartition(" ")[0] in CLAUDE.read_text("utf-8") for rule in rules)
