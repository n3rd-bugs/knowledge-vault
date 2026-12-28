"""What no verdict on conflicting notes may do (kbcore.review_pairs, review_pairs_plan)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import Implementation

from kbcore import (
    consolidation,
    db,
    items,
    review_apply,
    review_auto,
    review_moot,
    review_pairs,
    review_pairs_text,
    review_restore,
)
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.review import promote
from kbcore.review_recency import AUTO_RESOLVE_REASON
from kbcore.supersede import supersede
from kbmcp.server import mcp
from tests.review_batch_notes import handed_out, kb_review, note, row, status, verdict
from tests.review_pairs_notes import (
    ALL,
    carried_out,
    change,
    conflict,
    drawn,
    heir,
    judged,
    own_row,
    pair,
    word,
)

pytestmark = pytest.mark.usefixtures("kb")


@pytest.fixture(autouse=True)
def _knobs(monkeypatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "kb_review_batch_max", 10)
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    for name in ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    yield


def _document(item: int, title: str) -> None:
    """Turn the note into a document of a repository, as the scan stores one."""
    change("UPDATE items SET title = %s WHERE id = %s", title, item)
    change(
        "UPDATE sources SET kind = 'git', trust = 'verified' "
        "WHERE id = (SELECT source_id FROM items WHERE id = %s)",
        item,
    )


# --- notes that a person decided about ------------------------------------------


def test_a_confirmed_note_stays_and_the_owner_hears_of_it_once():
    qid, a, b = pair("one")
    promote(own_row(a))
    code, text, reply = drawn()
    assert re.search(r"^a note \d{4}-\d\d-\d\d, confirmed, note one-a: ", text.read_text(), re.M)
    judged(code, reply, {qid: "b: it was changed in August"})
    preview = kb_review(*ALL)
    assert "0 would go" in preview
    assert "1 pair left alone: the note that would go was saved with your key," in preview
    assert (
        "These stay, though the judge doubts them. Only you can decide about them:\n"
        f'  acme item {a} "note one-a" (saved with your key, confirmed or brought back): '
        f'item {b} "note one-b" holds, it was changed in August\n'
    ) in preview
    done = kb_review(*ALL, "--apply", "--check", word(preview))
    assert "1 pair judged" in done and status(a) == ("active", "verified") and not row(qid)[0]
    handed_out(code, hours_ago=48)
    assert review_pairs.waiting() == [], "they are not asked at every triage"


def test_a_doubted_note_does_not_lose_its_question():
    """What holds against it can go itself in the same run. Then the pair is closed, and the
    question goes on with the note that is there now."""
    a, b, c = (note(tag)[0] for tag in "abc")
    promote(own_row(a))
    first, second = conflict(a, b), conflict(b, c)
    code, _text, reply = drawn()
    judged(code, reply, {first: "b: newer", second: "b: newer still"})
    preview = kb_review(*ALL)
    kept = "(saved with your key, confirmed or brought back)"
    assert f'item {a} "note a" {kept}: item {c} "note c" holds' in preview
    kb_review(*ALL, "--apply", "--check", word(preview))
    assert heir(b)[:2] == ("superseded", c) and row(first)[0]
    ((left),) = review_pairs.waiting()
    assert {left.a, left.b} == {a, c}


def test_nor_does_it_after_a_cut(monkeypatch):
    """The plan made after the cut knows nothing of the doubt any more: the other note is gone."""
    a, b, c = (note(tag)[0] for tag in "abc")
    promote(own_row(a))
    first, second = conflict(a, b), conflict(b, c)
    code, _text, reply = drawn()
    judged(code, reply, {first: "b: newer", second: "b: newer still"})
    check, real = word(kb_review(*ALL)), review_moot.close_moot_contradictions

    def cut(_decided) -> int:
        raise KeyboardInterrupt

    def no_question(*_items) -> bool:
        raise KeyboardInterrupt

    asks = consolidation.record_contradiction
    monkeypatch.setattr(review_pairs.consolidation, "record_contradiction", no_question)
    with pytest.raises((KeyboardInterrupt, AssertionError)):
        kb_review(*ALL, "--apply", "--check", check)
    monkeypatch.setattr(review_pairs.consolidation, "record_contradiction", asks)
    monkeypatch.setattr(review_pairs.review_moot, "close_moot_contradictions", cut)
    with pytest.raises((KeyboardInterrupt, AssertionError)):
        kb_review(*ALL, "--apply", "--check", check)
    assert status(b)[0] == "superseded"
    monkeypatch.setattr(review_pairs.review_moot, "close_moot_contradictions", real)
    kb_review(*ALL, "--apply", "--check", check)
    ((left),) = review_pairs.waiting()
    assert {left.a, left.b} == {a, c}


def test_a_note_that_goes_is_not_named_as_one_that_stays():
    """One verdict cannot take it out because of the dates, another one can."""
    x, y, z = (note(tag)[0] for tag in "xyz")
    change("UPDATE items SET valid_from = '2026-10-01T00:00Z' WHERE id = %s", x)
    change("UPDATE items SET valid_from = '2026-09-01T00:00Z' WHERE id = %s", y)
    dates, plain = conflict(y, x), conflict(z, x)
    code, _text, reply = drawn()
    judged(code, reply, {dates: "a: newer", plain: "a: newer"})
    preview = kb_review(*ALL)
    assert '"note x" goes, "note z" holds' in preview and "These stay" not in preview
    kb_review(*ALL, "--apply", "--check", word(preview))
    assert heir(x)[:2] == ("superseded", z) and row(dates)[0] and row(plain)[0]


@pytest.mark.parametrize("how", ["restore", "archive --undo", "undo-auto"])
def test_a_note_that_the_owner_brought_back_does_not_go_again(how):
    """Something had taken it out, and the owner said no. The other one may still go."""
    a, b, c = (note(tag)[0] for tag in "abc")
    first, second = conflict(a, b), conflict(b, c)
    if how == "restore":
        supersede(b, new_item_id=a, reason=AUTO_RESOLVE_REASON)
        review_restore.restore_auto_resolved(b, apply=True)
    elif how == "archive --undo":
        items.archive_item(b)
        items.unarchive_item(b)
    else:
        verdict(own_row(b), "reject_noise")
        change("UPDATE review_queue SET resolved = true WHERE reason = 'contradiction'")
        assert review_apply.auto_apply_rejects()["applied_noise"] == 1
        review_apply.undo_auto_applied(datetime.now(UTC) - timedelta(minutes=5))
        change("UPDATE review_queue SET resolved = false WHERE reason = 'contradiction'")
    assert status(b)[0] == "active"
    code, text, reply = drawn()
    assert "brought back, note b" in text.read_text()
    judged(code, reply, {first: "a: newer", second: "a: newer"})
    preview = kb_review(*ALL)
    assert '"note c" goes, "note b" holds' in preview
    kb_review(*ALL, "--apply", "--check", word(preview))
    assert (status(b)[0], status(c)[0]) == ("active", "superseded")
    kb_review("dismiss", str(own_row(b)))  # its row is closed for another reason
    handed_out(code, hours_ago=24 * 91)
    code, text, reply = drawn()
    assert "brought back, note b" in text.read_text(), "nor in three months"
    judged(code, reply, {first: "a: newer"})
    assert "0 would go" in kb_review(*ALL)


def test_a_document_of_a_repository_is_corrected_there():
    """Its text would leave the KB because of one stale line, and the scan brings back nothing
    while the file is unchanged."""
    qid, a, b = pair("one")
    _document(a, "docs/INSTALL.md")
    code, text, reply = drawn()
    assert "document, docs/INSTALL.md" in text.read_text()
    judged(code, reply, {qid: "b: the port is another one"})
    preview = kb_review(*ALL)
    assert '"docs/INSTALL.md" (a document: correct the file): item' in preview
    assert '"note one-b" holds, the port is another one' in preview
    kb_review(*ALL, "--apply", "--check", word(preview))
    assert status(a)[0] == "active"


def test_two_documents_are_not_handed_out():
    _qid, a, b = pair("one")
    _document(a, "docs/A.md")
    _document(b, "docs/B.md")
    assert review_pairs.waiting() == []


# --- all of it, or nothing ------------------------------------------------------


def test_a_note_that_holds_must_not_have_begun_before_the_other():
    """The supersession refuses such dates, so the preview must not promise it."""
    qid, a, b = pair("one")
    change("UPDATE items SET valid_from = '2026-09-01T00:00Z' WHERE id = %s", a)
    change("UPDATE items SET valid_from = '2026-10-01T00:00Z' WHERE id = %s", b)
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: the move was cancelled"})
    preview = kb_review(*ALL)
    assert "1 pair left alone: the note that holds began before the one that would go" in preview
    kb_review(*ALL, "--apply", "--check", word(preview))
    assert status(b)[0] == "active" and not row(qid)[0]


def test_a_refused_supersession_leaves_the_pair_open(monkeypatch):
    qid, _a, b = pair("one")
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: newer"})
    check = word(kb_review(*ALL))

    def refuse(*args, conn, **kwargs) -> int:
        conn.execute("UPDATE items SET status = 'superseded' WHERE id = %s", (b,))
        raise InvalidOperation("half done")

    monkeypatch.setattr(review_pairs, "supersede", refuse)
    kb_review(*ALL, "--apply", "--check", check)
    assert status(b)[0] == "active" and not row(qid)[0]


def test_a_note_does_not_go_for_what_its_reader_did_not_see(monkeypatch):
    monkeypatch.setattr(review_pairs_text, "BODY", 60)
    a, b = note("a")[0], note("b", body="The port is 8080. " * 9)[0]
    first, second = conflict(a, b), conflict(b, note("c")[0])
    code, text, reply = drawn()
    assert re.search(r"^b note .+: The port is 8080\..+ …$", text.read_text(), re.M)
    judged(code, reply, {first: "a: says the same", second: "a: newer"})
    preview = kb_review(*ALL)
    assert "1 pair left alone: its reader saw only the beginning of the note that would go" in (
        preview
    )
    assert "1 would go" in preview, "the other way round nothing is lost"
    assert row(first)[1]["batches"][code]["cut"] == [b]


# --- the night after ------------------------------------------------------------


@pytest.mark.parametrize("said", ["a: newer", "both: two machines", "elsewhere"])
def test_the_night_does_not_take_out_what_the_reader_kept(said):
    """An old verdict of the local model waited there, and only the open pair stood in its way.
    So both notes would have been gone one night after the yes."""
    a, own = note("a")
    b, _other = note("b")
    verdict(own, "reject_noise")
    words = {conflict(a, b): "a: newer" if said == "elsewhere" else said}
    if said == "elsewhere":  # b goes for c, and the pair of a closes with it
        words = {conflict(note("c")[0], b): "a: newest", **words}
    code, _done = carried_out(words)
    review_apply.auto_apply_rejects()
    assert status(a)[0] == "active"
    assert status(b)[0] == ("active" if said.startswith("both") else "superseded")
    kb_review("undo-auto", "--batch", code)
    assert [status(i)[0] for i in (a, b)] == ["active"] * 2
    assert not row(own)[0], "its row is open again"


def test_what_the_reader_kept_is_safe_although_the_other_note_went_before(monkeypatch):
    """Between the answer and the yes a night passed, and it settled another pair of the other
    note. The verdict on this pair does nothing any more, but the reader did speak for the note."""
    (a, own), (b, _), (c, _) = note("a"), note("b"), note("c")
    verdict(own, "reject_noise")
    qid = conflict(a, b)
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: newer"})
    supersede(b, new_item_id=c, reason=AUTO_RESOLVE_REASON)
    kb_review(*ALL, "--apply", "--check", word(kb_review(*ALL)))
    assert row(qid)[0], "nothing is left to ask"
    review_apply.auto_apply_rejects()
    assert status(a)[0] == "active"


def test_nor_what_the_local_model_says_about_it_later():
    qid, a, b = pair("one")
    carried_out({qid: "a: newer"})
    verdict(own_row(a), "reject_noise")
    assert review_apply.auto_apply_rejects()["skipped_heir"] == 1
    assert (status(a)[0], status(b)[0]) == ("active", "superseded")


def test_an_old_verdict_does_not_take_out_what_the_owner_brought_back():
    qid, _a, b = pair("one")
    verdict(own_row(b), "reject_noise")
    code, _done = carried_out({qid: "a: newer"})
    kb_review("undo-auto", "--batch", code)
    kb_review("dismiss", str(qid))
    review_apply.auto_apply_rejects()
    assert status(b)[0] == "active" and not row(own_row(b))[0]


def test_an_older_veto_does_not_keep_a_decided_pair_open():
    """The owner once opened the pair again. Now one of its two notes goes with their yes."""
    a, b, c = (note(tag)[0] for tag in "abc")
    old = conflict(a, b)
    supersede(b, new_item_id=a, reason=AUTO_RESOLVE_REASON)
    review_restore.restore_auto_resolved(b, apply=True)
    carried_out({old: "both: two machines", conflict(c, a): "a: newest"})
    assert status(a)[0] == "superseded" and row(old)[0]


def test_what_comes_back_after_a_night_is_judged_again():
    qid, _a, b = pair("one")
    code, _done = carried_out({qid: "a: newer"})
    assert review_auto.close_moot_rows() == 1 and row(own_row(b))[0]
    kb_review("undo-auto", "--batch", code)
    assert status(b)[0] == "active" and not row(own_row(b))[0]


def test_a_note_that_comes_back_has_no_end_that_it_did_not_have():
    qid, a, b = pair("one")
    change("UPDATE items SET valid_from = '2026-10-01T00:00Z' WHERE id = %s", a)

    def end() -> object:
        with db.connect() as conn:
            return conn.execute("SELECT valid_to FROM items WHERE id = %s", (b,)).fetchone()[0]

    code, _done = carried_out({qid: "a: newer"})
    assert end() is not None
    kb_review("undo-auto", "--batch", code)
    assert end() is None


# --- the other ways in ----------------------------------------------------------


def test_no_answer_about_pairs_comes_in_over_mcp():
    """It would have marked the batch as finished without doing anything."""
    qid, _a, _b = pair("one")
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: newer"})

    async def hand_in(**more: object) -> None:
        who = Implementation(name="claude-ai", version="0")
        async with Client(mcp, client_info=who) as client:
            answer = {"answer": reply.read_text(), "by": "sonnet"}
            await client.call_tool("kb_review_verdicts", {**answer, **more})

    for more in ({}, {"apply": True, "check": "00000000"}):
        with pytest.raises(ToolError, match="is about pairs of notes: kb review verdicts --all"):
            asyncio.run(hand_in(**more))
    assert "done" not in row(qid)[1]["batches"][code]
    assert f"batch {code}: it is judged" in kb_review("batch", "--all")
