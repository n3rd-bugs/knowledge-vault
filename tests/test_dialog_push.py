"""The push about a dialog that nobody answers: the real script and the real endpoint.

A dialog stops the session, and no event tells of it afterwards. So the hook starts a second half
before the dialog opens; here it waits a second, not three minutes.
"""

# ruff: noqa: F811 — the fixtures of other files
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kbcore import principals, tool_calls
from tests.test_dialog_note import ASK, OTHER, PLAN, QUESTION
from tests.test_session_mail_client import app, server  # noqa: F401 — fixtures
from tests.test_turn_note import ollama  # noqa: F401
from tests.test_turn_note_push import Session, Web, _ask, _plain, phone  # noqa: F401

GIVEN = {"questions": [QUESTION, OTHER]}
WAITS = "Claude waits - Trader @ box"
NOTE = "Old exports: Shall I delete the 12 old files now?\nand 1 more question"
WAIT = 1.0


def _result(dialog: str, said: str = "Yes") -> str:
    part = {"tool_use_id": dialog, "type": "tool_result", "content": said}
    return json.dumps({"type": "user", "message": {"role": "user", "content": [part]}})


class Asking(Session):
    """A session whose transcript holds an earlier dialog with its answer, and one that is open."""

    def __init__(self, tmp: Path, url: str, phone: Web):
        super().__init__(tmp, url, phone)
        self.transcript = self.home / "s1.jsonl"
        self.transcript.write_text(_result("toolu_old") + "\n")

    def asks(
        self, tool: str = ASK, given: object = None, *, where: Path | None = None, **more: object
    ) -> float:
        """Claude Code runs the hook, and opens the dialog once it has returned. -> seconds"""
        env = {k: str(v) for k, v in more.items() if k.isupper()}
        event = {
            "hook_event_name": "PreToolUse",
            "session_id": "s1",
            "transcript_path": str(self.transcript),
            "cwd": str(where or self.cwd),
            "tool_name": tool,
            "tool_input": GIVEN if given is None else given,
            "tool_use_id": "toolu_new",
        } | {k: v for k, v in more.items() if not k.isupper()}
        begin = time.monotonic()
        hook = subprocess.Popen(
            ["bash", str(self.hooks / "notify-complete.sh"), "PreToolUse"],
            env=self.env(**{"KB_DIALOG_SECONDS": str(WAIT)} | env),
            cwd=self.home,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        said = hook.communicate(json.dumps(event, ensure_ascii=False).encode(), timeout=30)
        took = time.monotonic() - begin
        try:
            os.killpg(hook.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        assert (hook.returncode, *said) == (0, b"", b"")
        self.writes({"type": "assistant", "content": [{"type": "tool_use", "id": "toolu_new"}]})
        return took

    def writes(self, record: object) -> None:
        with self.transcript.open("a") as fh:
            fh.write((record if isinstance(record, str) else json.dumps(record)) + "\n")

    def hears_nothing(self, phone: Web) -> None:
        time.sleep(WAIT + 1.2)
        assert not phone.got
        assert self.left_behind() == []


@pytest.fixture()
def pc(server, tmp_path, phone) -> Asking:
    return Asking(tmp_path, server, phone)


def test_a_dialog_that_stays_open_is_announced_once(pc, ollama, phone):
    assert pc.asks() < WAIT, "the dialog opens only when the hook has returned"
    pc.writes(_result("toolu_other"))  # of a tool that ran beside it
    pc.writes({"type": "progress", "toolUseID": "toolu_new"})
    assert not phone.got
    assert phone.push() == (WAITS, NOTE)
    assert pc.left_behind() == [] and not ollama.asked


@pytest.mark.parametrize(
    "record",
    [
        _result("toolu_new"),
        _result("toolu_new", "[Request interrupted by user for tool use]"),
        _result("toolu_new").replace('": "', '":"'),
    ],
    ids=["answered", "waved away", "without blanks"],
)
def test_an_answered_dialog_is_not_announced(pc, ollama, phone, record):
    pc.asks()
    pc.writes(record)
    pc.hears_nothing(phone)


def test_a_session_that_is_gone_is_not_announced(pc, ollama, phone):
    pc.asks()
    pc.transcript.unlink()
    pc.hears_nothing(phone)


def test_a_plan_waits_as_well(pc, ollama, phone):
    pc.asks(PLAN, {"plan": "# Move the import to the new disk\n\nFirst, stop it."})
    assert phone.push() == (WAITS, "Plan to approve: Move the import to the new disk")


def test_the_turn_goes_on_behind_a_dialog(pc, ollama, phone):
    """Its push at the end says how long the whole turn took."""
    (pc.state / "turns").mkdir()
    (pc.state / "turns" / "s1").write_text("1\n")
    pc.asks()
    assert (pc.state / "turns" / "s1").read_text() == "1\n"
    assert phone.push()[0] == WAITS
    pc.ends(KB_TURN_NOTE="0")
    assert _plain(phone.push())


@pytest.mark.parametrize(
    ("line", "seconds"),
    [
        ("", "180"),
        ("NTFY_DIALOG_MINUTES=20", "1200"),
        ("NTFY_DIALOG_MINUTES=1\r", "60"),
        ("NTFY_DIALOG_MINUTES=soon", "180"),
        ("NTFY_DIALOG_MINUTES=0", ""),
    ],
)
def test_a_machine_says_how_long_a_dialog_may_stay_open(pc, ollama, phone, line, seconds):
    slept = pc.home / "slept"
    stub = pc.bin / "sleep"
    stub.write_text(
        '#!/usr/bin/env bash\ncase "$1" in 0.*) exec /bin/sleep "$1" ;; esac\n'
        f'echo "$1" >>"{slept}"\n'
    )
    stub.chmod(0o755)
    with pc.notify.open("a", newline="") as fh:
        fh.write(f"{line}\n")
    pc.asks(KB_DIALOG_SECONDS="")
    if seconds:
        assert phone.push() == (WAITS, NOTE)
        assert slept.read_text().split()[0] == seconds
    else:
        pc.hears_nothing(phone)


@pytest.mark.parametrize(
    "more",
    [
        {"CLAUDE_CODE_SESSION_ATTENDED": "0"},
        {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
        {"KB_HOOK_GUARD": "1"},
        {"agent_id": "a1"},
        {"tool_use_id": ""},
        {"transcript_path": "/nowhere/s1.jsonl"},
    ],
    ids=["said", "older", "ours", "sub-agent", "no number", "no transcript"],
)
def test_nobody_is_told_where_no_person_is_asked_or_nothing_can_be_known(pc, ollama, phone, more):
    pc.asks(**more)
    pc.hears_nothing(phone)


def test_a_question_that_speaks_of_agents_is_announced(pc, ollama, phone):
    pc.asks(given={"questions": [{"question": 'Is "agent_id" in the event?', "header": ""}]})
    assert phone.push() == (WAITS, 'Is "agent_id" in the event?')


@pytest.mark.parametrize("why", ["switched off", "KB away", "KB silent"])
def test_without_the_kb_it_says_only_that_there_is_a_question(pc, ollama, phone, why, monkeypatch):
    if why == "KB away":
        pc.kb_is("http://127.0.0.1:9")
    if why == "KB silent":
        monkeypatch.setattr("kbcore.config.settings.kb_turn_note_models", "")
    pc.asks(KB_TURN_NOTE="0" if why == "switched off" else "1")
    assert phone.push() == (WAITS, "An open question in the session.")
    assert pc.left_behind() == (["down"] if why == "KB away" else [])


def test_a_name_in_other_letters_is_in_the_text(pc, ollama, phone):
    folder = pc.home / "Größe"
    folder.mkdir()
    (pc.state / "s1.project").write_text("trader\tcwd\n")
    pc.asks(where=folder)
    assert phone.push() == ("Claude Code", f"Claude waits - Größe @ box\n{NOTE}")


def test_the_log_tells_a_dialog_from_the_end_of_a_turn(pc, ollama, phone):
    pc.asks()
    phone.push()
    fired, pushed = (pc.hooks / "notify.log").read_text().splitlines()
    assert re.fullmatch(r"[\d:]+ fired dialog sid=s1 proj=Trader", fired), fired
    assert pushed.endswith("push rc=0 http=200")


def test_the_endpoint_reads_the_dialog_and_counts_it(app, ollama, monkeypatch):
    monkeypatch.undo()  # the real counter
    monkeypatch.setattr("kbcore.config.settings.kb_turn_note_models", "big:12b")
    own = principals.create_principal("trader@pc", kind="token", role="contributor")[1]
    principals.grant("trader@pc", "trader", rw=True)
    event = {"tool_name": ASK, "tool_input": GIVEN, "last_assistant_message": "All 7 tests pass."}
    answer = _ask(TestClient(app), own, json.dumps(event).encode())
    assert (answer.status_code, answer.text) == (200, f"{NOTE}\n@kb-mail\n")
    assert {(u.tool, u.calls) for u in tool_calls.usage(1)} >= {("dialog_note", 1)}
