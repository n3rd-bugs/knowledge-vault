"""kb_review_batch and kb_review_verdicts: "do the triage" in a chat (kbmcp.tools_batches).
Real DB in kb_test; the chat's model is a text that a test writes."""

from __future__ import annotations

import asyncio
import re

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import Implementation

from kbcore import principals, review_apply, scope
from kbcore.config import settings
from kbcore.items import set_project
from kbmcp import tools_batches
from tests.review_batch_notes import answer, everything, note, row, stamps, status

pytestmark = pytest.mark.usefixtures("kb")


@pytest.fixture(autouse=True)
def _knobs(monkeypatch) -> None:
    monkeypatch.setattr(settings, "kb_review_batch_max", 200)
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    monkeypatch.setattr(settings, "kb_review_codex_projects", "")


def _call(tool: str, client: str = "claude-code", **args) -> str:
    from kbmcp.server import mcp

    async def run():
        async with Client(mcp, client_info=Implementation(name=client, version="0")) as c:
            return (await c.call_tool(tool, args)).content[0].text

    return asyncio.run(run())


def _code(text: str) -> str:
    return re.match(r"batch ([0-9a-f]{6})\n", text).group(1)


def test_a_chat_judges_a_batch():
    (empty, _), (kept, q_kept), (best, q_best) = note("empty"), note("kept"), note("best")
    text = _call("kb_review_batch")
    code = _code(text)
    assert "n note empty: body empty" in text and set(stamps(code)) == {empty, kept, best}
    assert _call("kb_review_batch").startswith("nothing to judge")

    said = answer(code, {empty: "noise: says nothing", best: "confirm: nothing else says it"})
    before = everything()
    dry = _call("kb_review_verdicts", answer=said, by="opus-4.6")
    assert dry.startswith(f"batch {code}, judged by opus-4.6: 3 notes. Dry run, nothing is changed")
    word = re.search(r"apply=true, check='([0-9a-f]{8})'\.$", dry).group(1)
    for text, check in ((said, None), (answer(code), word)):
        with pytest.raises(ToolError, match="Look at the preview first"):
            _call("kb_review_verdicts", answer=text, by="opus-4.6", apply=True, check=check)
    assert everything() == before, "apply is false unless the chat says otherwise"

    done = _call("kb_review_verdicts", answer=said, by="opus-4.6", apply=True, check=word)
    assert "opus-4.6 read 3 notes." in done and "worth your yes 1" in done
    assert f"kb review undo-auto --batch {code}" in done
    assert status(empty)[0] == "archived" and row(q_kept)[0] and not row(q_best)[0]
    assert status(best) == ("active", "unverified")
    listed = _call("kb_review_list", show="confirm")
    assert "worth a yes, says opus-4.6: nothing else says it" in listed and "note best" in listed
    with pytest.raises(ToolError, match="finished already"):
        _call("kb_review_verdicts", answer=said, by="opus-4.6", apply=True)
    review_apply.undo_auto_applied(batch=code)
    assert status(empty)[0] == "active"


def test_a_chat_gets_a_smaller_batch(monkeypatch):
    for n in range(4):
        note(f"n{n}")
    monkeypatch.setattr(tools_batches, "MOST", 3)
    assert len(stamps(_code(_call("kb_review_batch", n=50)))) == 3
    assert (tools_batches.USUAL, len(stamps(_code(_call("kb_review_batch", n=1))))) == (60, 1)


def test_the_notes_about_the_kb_itself_stay_out_where_the_test_questions_are_missing(
    monkeypatch, tmp_path
):
    from kbcore import eval_harness

    monkeypatch.setattr(eval_harness, "GOLDEN_PATH", tmp_path / "none.yaml")
    item, _ = note("item")
    note("own", project="kb-system")
    assert set(stamps(_code(_call("kb_review_batch")))) == {item}


@pytest.mark.parametrize("client", ["codex-mcp-client", "openai-mcp", "mcp", ""])
def test_a_client_that_is_not_claude_sees_what_codex_may_see(client, monkeypatch):
    item, _ = note("open")
    note("closed", project="globex")
    with pytest.raises(ToolError, match="KB_REVIEW_CODEX_PROJECTS.*Only Claude may see every"):
        _call("kb_review_batch", client)
    monkeypatch.setattr(settings, "kb_review_codex_projects", "acme")
    text = _call("kb_review_batch", client)
    assert set(stamps(_code(text))) == {item} and "globex" not in text
    assert "1 notes" in _call("kb_review_verdicts", client, answer=answer(_code(text)), by="codex")

    for_claude = _call("kb_review_batch", "Anthropic/ClaudeAI")
    assert "## globex" in for_claude
    with pytest.raises(ToolError, match="projects that Codex may not see") as refused:
        _call("kb_review_verdicts", client, answer=answer(_code(for_claude)), by="codex")
    assert "note closed" not in str(refused.value)
    monkeypatch.setattr(settings, "kb_review_codex_projects", "initech")  # the owner took it off
    with pytest.raises(ToolError, match="projects that Codex may not see"):
        _call("kb_review_verdicts", client, answer=answer(_code(text)), by="codex")


def test_only_the_owner_may_use_them():
    """A machine's own token and a guest with the right to write are refused alike."""
    note("n")
    said = answer(_code(_call("kb_review_batch")))
    set_project("acme", public=False)
    for name in ("acme@laptop", "grace"):
        principals.create_principal(name, kind="token", role="reviewer")
        principals.grant(name, "acme", rw=True)
    before = everything()
    for name in ("acme@laptop", "grace"):
        with scope.use_principal(principals.resolve_name(name)):
            for tool, args in (
                ("kb_review_batch", {}),
                ("kb_review_verdicts", {"answer": said, "by": "sonnet", "apply": True}),
            ):
                with pytest.raises(ToolError, match="owner only"):
                    _call(tool, **args)
    assert everything() == before


def test_zero_switches_both_off(monkeypatch):
    note("n")
    said = answer(_code(_call("kb_review_batch")))
    monkeypatch.setattr(settings, "kb_review_batch_max", 0)
    for tool, args in (
        ("kb_review_batch", {}),
        ("kb_review_verdicts", {"answer": said, "by": "x"}),
    ):
        with pytest.raises(ToolError, match="KB_REVIEW_BATCH_MAX=0"):
            _call(tool, **args)


def test_the_prompt_walks_through_a_batch():
    from kbmcp.server import mcp

    note("a secret of the owner")

    async def read():
        async with Client(mcp) as c:
            return (await c.get_prompt("triage-review", {})).messages[0].content.text

    text = asyncio.run(read())
    order = [text.index(words) for words in ("kb_review_batch()", "(answer=...", "apply=true")]
    assert order == sorted(order) and "a secret of the owner" not in text
