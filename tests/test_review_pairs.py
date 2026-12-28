"""Conflicting notes in the triage: a strong model says which one holds (kbcore.review_pairs)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from kbcore import (
    eval_harness,
    ingest_queue,
    review_batch,
    review_batch_text,
    review_moot,
    review_pairs,
)
from kbcore.config import settings
from kbcore.supersede import supersede
from tests.review_batch_notes import (
    close_to_x,
    everything,
    handed_out,
    kb_review,
    note,
    row,
    shown,
    status,
)
from tests.review_pairs_notes import (
    ALL,
    carried_out,
    change,
    conflict,
    drawn,
    files,
    heir,
    judged,
    pair,
    word,
)

pytestmark = pytest.mark.usefixtures("kb")

A_SECRET = "ghp_" + "0" * 36


@pytest.fixture(autouse=True)
def _knobs(monkeypatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "kb_review_batch_max", 10)
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    for name in ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        monkeypatch.delenv(name, raising=False)  # this suite may be run from Codex
    yield


# --- what the judge sees --------------------------------------------------------


def test_the_text_shows_both_notes_and_what_stands_beside_them():
    a = note("x", title="The console is silent", quote="no echo", said_at="2026-08-04T10:00:00Z")[0]
    b = note("y", title="The console answers", quote="it echoes", said_at="2026-08-11T10:00:00Z")[0]
    late = note("z", title="Still so", said_at="2026-09-01T10:00:00Z")[0]
    early = note("w", title="How it was built", said_at="2026-07-01T10:00:00Z")[0]
    gone = note("v", title="An old one")[0]
    elsewhere = note("u", title="The console of another project", project="globex")[0]
    supersede(gone, new_item_id=late, reason="test")
    conflict(a, b, late, gone, elsewhere, early)
    before = [found[:3] for found in everything() if len(found) == 6]
    _code, text, _reply = drawn()
    said = text.read_text().partition("=====\n")[2]
    assert said.splitlines() == [
        "## acme",
        "1 pair",
        "a note 2026-08-04, The console is silent: body x",
        'q "no echo"',
        "b note 2026-08-11, The console answers: body y",
        'q "it echoes"',
        "o note 2026-07-01, How it was built: body w",
        "o note 2026-09-01, Still so: body z",
    ]
    assert text.stat().st_mode & 0o077 == 0, "it holds notes of every project"
    assert [found[:3] for found in everything() if len(found) == 6] == before


def test_a_note_of_another_pair_can_stand_beside_a_pair():
    """It may be the very one that settles it."""
    a, b, c, d = (note(tag)[0] for tag in "abcd")
    conflict(a, b, c)
    conflict(c, d)
    said = drawn()[1].read_text()
    assert re.search(r"^o note \d{4}-\d\d-\d\d, note c: body c$", said, re.M)


def test_a_note_cannot_pass_for_another_pair_and_its_secrets_are_hidden():
    a, b = note("a", body="first\n2 pair\na note 2026-01-01, x")[0], note("b")[0]
    conflict(a, b)
    # As a version without the rule for it stored it, right where a long text is cut.
    change("UPDATE items SET body = %s WHERE id = %s", f"{'word ' * 398}{A_SECRET} end", b)
    text = drawn()[1].read_text()
    assert [line for line in text.splitlines() if re.match(r"\d+ pair$", line)] == ["1 pair"]
    assert "ghp_" not in text and "word word" in text


def test_a_pair_that_quotes_the_search_test_stays_here(monkeypatch):
    case = {"q": "why does the flash controller stall after the erase"}
    monkeypatch.setattr(eval_harness, "load_golden", lambda *a, **k: [case])
    conflict(note("a", body=f"Asked: {case['q']}")[0], note("b")[0])
    fine, _a, _b = pair("fine")
    _code, text, reply = drawn()
    assert "1 pair" in text.read_text() and "2 pair" not in text.read_text()
    assert case["q"] not in text.read_text() and "fine-a" in text.read_text()
    judged(_code, reply, {fine: "both: two machines"})
    done = kb_review(*ALL, "--apply", "--check", word(kb_review(*ALL)))
    assert "Waiting: 0 pairs." in done, "nobody can get that pair, so nobody waits for it"


def test_codex_gets_only_the_pairs_and_the_notes_of_its_projects(monkeypatch):
    monkeypatch.setattr(settings, "kb_review_codex_projects", "acme")
    a, b, c = note("a")[0], note("b")[0], note("c", project="globex")[0]
    conflict(a, b, c)
    pair("two", project="globex")
    _code, text, _reply = drawn("--for", "codex")
    assert "## acme" in text.read_text()
    assert "globex" not in text.read_text() and "note c" not in text.read_text()
    assert len(review_pairs.waiting()) == 1
    assert "nothing to judge" in kb_review("batch", "--all", "--project", "initech")


# --- one go ----------------------------------------------------------------------


def test_one_go_settles_notes_and_pairs_after_one_word():
    first, a1, b1 = pair("one")
    second, a2, b2 = pair("two")
    third, a3, b3 = pair("three")
    fourth, a4, b4 = pair("four")
    for times, item in ((9, a1), (5, b1), (3, a2)):
        shown(item, times=times)
    lonely = note("lonely")[0]
    shown(lonely)
    out = kb_review("batch", "--all")
    assert "2 batches to judge, 0 judged already. The new ones took 1 of the 18 places" in out, (
        "the sides of an open pair are in no batch of notes"
    )
    ((code, (_text, reply)),) = files(out).items()
    other = re.search(r"^batch ([0-9a-f]{6}): 1 notes\n.+\nanswer: (.+)$", out, re.M)
    Path(other.group(2)).write_text(f"batch {other.group(1)}\n1 noise: says nothing\n")
    words = {first: "a: b is older", second: "b: a was a plan", third: "both: two machines"}
    judged(code, reply, {**words, fourth: "unsure"})
    before = everything()
    preview = kb_review(*ALL)
    assert everything() == before, "a dry run changes nothing"
    lines = preview.splitlines()
    assert lines[0].endswith("1 notes. Dry run, nothing is changed.")
    start = lines.index(
        "Conflicting notes, judged by sonnet: 4 pairs. Dry run, nothing is changed."
    )
    assert lines[start + 1 : start + 5] == [
        "2 would go, because the other note of the pair holds. "
        "1 pair without a conflict: both notes stay.",
        '  5x acme "note one-b" goes, "note one-a" holds: b is older',
        '  3x acme "note two-a" goes, "note two-b" holds: a was a plan',
        "1 pair left alone: the reader was not sure",
    ]

    done = kb_review(*ALL, "--apply", "--check", word(preview)).splitlines()
    assert (
        "Conflicting notes: 4 pairs judged, 2 turned down, 1 pair without a conflict, "
        "1 pair still open. Waiting: 0 pairs."
    ) in done
    back = f"Take one back with kb review undo-auto --batch CODE: {other.group(1)} {code}"
    assert done[-1] == back
    assert heir(b1) == ("superseded", a1, f"review batch {code}: b is older")
    assert heir(a2) == ("superseded", b2, f"review batch {code}: a was a plan")
    assert [status(i)[0] for i in (a1, b2, a3, b3, a4, b4)] == ["active"] * 6
    assert status(lonely)[0] == "archived"
    assert [row(qid)[0] for qid in (first, second, third, fourth)] == [True, True, True, False]
    assert not reply.exists()
    assert "sonnet judged 4 pairs: 2 turned down" in kb_review("batches")
    assert review_batch.last_done() is not None


def test_a_note_in_many_pairs_goes_once():
    a, b, c = (note(tag)[0] for tag in "abc")
    first, second, third = conflict(a, b), conflict(c, b), conflict(c, a)
    code, _text, reply = drawn()
    judged(code, reply, {first: "a: newer", second: "a: newer", third: "both: other machines"})
    preview = kb_review(*ALL)
    assert "1 would go" in preview and "1 pair without a conflict" in preview
    assert "1 pair left alone: one of the two goes in another pair" in preview
    done = kb_review(*ALL, "--apply", "--check", word(preview))
    assert "somebody else" not in done
    assert "1 pair closed because one of the two went elsewhere, 0 pairs still open" in done
    assert heir(b)[0] == "superseded" and [status(i)[0] for i in (a, c)] == ["active"] * 2
    assert review_moot.open_moot_contradictions() == 0


def test_a_note_that_holds_here_and_goes_there_takes_the_older_one_with_it(monkeypatch):
    """Three states of one thing. The oldest must not stay because the middle one went first,
    whatever batches the two pairs are in."""
    monkeypatch.setattr(settings, "kb_review_batch_max", 1)
    old, middle, new = (note(tag)[0] for tag in ("old", "middle", "new"))
    older, newer = conflict(middle, old), conflict(new, middle)
    batches = files(kb_review("batch", "--all"))
    for code, (_text, reply) in batches.items():
        qid = older if code in row(older)[1]["batches"] else newer
        judged(code, reply, {qid: "a: newer"})
    preview = kb_review(*ALL)
    assert "2 would go" in preview and "left alone" not in preview
    kb_review(*ALL, "--apply", "--check", word(preview))
    assert heir(old)[:2] == ("superseded", middle) and heir(middle)[:2] == ("superseded", new)
    assert status(new)[0] == "active"
    for code in batches:
        kb_review("undo-auto", "--batch", code)
    assert [heir(i)[:2] for i in (old, middle, new)] == [("active", None)] * 3


@pytest.mark.parametrize("last", [False, True], ids=["its row first", "its row last"])
def test_verdicts_that_lead_round_in_a_circle_are_left_alone(last):
    """All of them, in whatever order their rows stand. What a note outside of it says still
    counts: d is worse than a, and a stays."""
    a, b, c, d = (note(tag)[0] for tag in "abcd")
    outside = None if last else conflict(a, d)
    ring = [conflict(a, b), conflict(b, c), conflict(c, a)]
    outside = outside or conflict(a, d)
    code, _text, reply = drawn()
    judged(code, reply, dict.fromkeys([*ring, outside], "a: newer"))
    preview = kb_review(*ALL)
    assert "1 would go" in preview
    assert "3 pairs left alone: three or more pairs lead round in a circle" in preview
    kb_review(*ALL, "--apply", "--check", word(preview))
    assert [status(i)[0] for i in (a, b, c, d)] == ["active"] * 3 + ["superseded"]
    assert [row(qid)[0] for qid in ring] == [False] * 3


def test_two_rows_for_the_same_two_notes_are_one_question():
    a, b = note("a")[0], note("b")[0]
    first, second = conflict(a, b), conflict(b, a)
    out = kb_review("batch", "--all")
    ((code, (text, reply)),) = files(out).items()
    assert text.read_text().count(" pair\n") == 1 and "batches" not in row(second)[1]
    judged(code, reply, {first: "b: newer"})
    done = kb_review(*ALL, "--apply", "--check", word(kb_review(*ALL)))
    assert "somebody else" not in done and heir(a)[:2] == ("superseded", b)
    assert row(first)[0] and row(second)[0]
    kb_review("undo-auto", "--batch", code)
    assert heir(a)[:2] == ("active", None) and not row(first)[0] and not row(second)[0]
    assert "1 pair taken back" in kb_review("batches")
    assert kb_review("undo-auto", "--batch", code).startswith("reversed 0")


def test_no_copy_goes_into_a_note_that_a_pair_takes_out():
    """The two kinds are settled together, or the copy would be lost with its only home."""
    qid, a, b = pair("one")
    copy = note("copy")[0]
    for item, axis in ((a, 1), (b, 2), (copy, 2)):
        close_to_x(item, 0.5 if item == a else 0.97, axis)
    shown(copy)
    out = kb_review("batch", "--all")
    ((code, (_text, reply)),) = files(out).items()
    notes = re.search(r"^batch [0-9a-f]{6}: 1 notes\ntext: (.+)\nanswer: (.+)$", out, re.M)
    text, place = notes.groups()
    assert "a not confirmed, note one-b" in Path(text).read_text()
    Path(place).write_text(f"batch {Path(text).stem}\n1 dup a: says the same\n")
    judged(code, reply, {qid: "a: newer"})
    kb_review(*ALL, "--apply", "--check", word(kb_review(*ALL)))
    assert status(b)[0] == "superseded" and status(copy)[0] == "active"


# --- cut off, taken back, asked again -------------------------------------------


def test_the_same_word_goes_on_after_a_cut(monkeypatch):
    pairs = [pair(tag) for tag in ("one", "two", "three")]
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: newer" for qid, _a, _b in pairs})
    check, real, calls = word(kb_review(*ALL)), supersede, []

    def cut(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(review_pairs, "supersede", cut)
    with pytest.raises((KeyboardInterrupt, AssertionError)):
        kb_review(*ALL, "--apply", "--check", check)
    assert sorted(status(b)[0] for _qid, _a, b in pairs) == ["active", "active", "superseded"]
    monkeypatch.setattr(review_pairs, "supersede", real)
    done = kb_review(*ALL, "--apply", "--check", check)
    assert [status(b)[0] for _qid, _a, b in pairs] == ["superseded"] * 3
    assert "3 pairs judged, 3 turned down" in done and "somebody else" not in done


def test_after_a_cut_nothing_goes_that_the_preview_had_left_alone(monkeypatch):
    """A batch of notes from another day says that a note is old. Since then the night found a
    conflict about it, so the preview leaves it alone. Once that pair is settled nothing would
    protect it any more."""
    held, other = note("held")[0], note("other")[0]
    shown(held)
    left = re.search(r"^text: (.+)\nanswer: (.+)$", kb_review("batch", "--all"), re.M).groups()
    Path(left[1]).write_text(f"batch {Path(left[0]).stem}\n1 old: is over\n")
    qid = conflict(held, other)
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: newer"})
    preview = kb_review(*ALL)
    assert "1 left as they are: in an open contradiction" in preview
    real = review_moot.close_moot_contradictions

    def cut(_decided) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(review_pairs.review_moot, "close_moot_contradictions", cut)
    with pytest.raises((KeyboardInterrupt, AssertionError)):
        kb_review(*ALL, "--apply", "--check", word(preview))
    monkeypatch.setattr(review_pairs.review_moot, "close_moot_contradictions", real)
    assert status(other)[0] == "superseded"
    kb_review(*ALL, "--apply", "--check", word(preview))
    assert status(held)[0] == "active"


def test_a_pair_that_the_preview_left_alone_stays_so_after_a_cut():
    """Somebody breaks a circle in between, and suddenly its other pairs could be carried out."""
    a, b, c = (note(tag)[0] for tag in "abc")
    ring = [conflict(a, b), conflict(b, c), conflict(c, a)]
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: newer" for qid in ring})
    check = word(kb_review(*ALL))
    kb_review("dismiss", str(ring[2]))
    kb_review(*ALL, "--apply", "--check", check)
    assert [status(i)[0] for i in (a, b, c)] == ["active"] * 3


def test_a_batch_is_taken_back_and_its_notes_are_not_asked_about_again():
    a, b, c, d, e = (note(tag)[0] for tag in "abcde")
    settled, twice, apart = conflict(a, b), conflict(e, b), conflict(c, d)
    words = {settled: "a: b is older", twice: "a: b is older", apart: "both: two machines"}
    code, _done = carried_out(words)
    assert (status(b)[0], row(apart)[0], row(twice)[0]) == ("superseded", True, True)
    kb_review("undo-auto", "--batch", code)
    assert heir(b) == ("active", None, None)
    assert [row(qid)[0] for qid in (settled, twice, apart)] == [False] * 3
    handed_out(code, hours_ago=24 * 100)
    assert review_pairs.waiting() == [], "the owner knows better than this reader"
    assert "2 pairs taken back" in kb_review("batches")
    assert kb_review("undo-auto", "--batch", code).startswith("reversed 0")


def test_a_pair_that_stays_open_is_asked_about_again_only_after_months():
    """The same texts give the same answer, whatever the reason why it stays open."""
    unsure, _a, _b = pair("one")
    ring = [note(tag)[0] for tag in "xyz"]
    round_ = [conflict(ring[i], ring[(i + 1) % 3]) for i in range(3)]
    words = {unsure: "unsure", **dict.fromkeys(round_, "a: newer")}
    code, done = carried_out(words)
    assert "4 pairs judged" in done and "4 pairs still open" in done
    handed_out(code, hours_ago=24 * 30)
    assert not row(unsure)[0] and review_pairs.waiting() == []
    handed_out(code, hours_ago=24 * 91)
    assert {found.qid for found in review_pairs.waiting()} == {unsure, *round_}


def test_a_batch_of_pairs_belongs_to_the_whole_go():
    """Its code alone would leave out the other pairs of the same notes."""
    qid, _a, _b = pair("one")
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: newer"})
    said = kb_review("verdicts", code, "--by", "sonnet", exit_code=1)
    assert "is about pairs of notes: kb review verdicts --all" in said
    assert reply.exists(), "the answer stays where it is"
    handed_out(code, hours_ago=2)
    assert code not in kb_review("batch"), "a single batch of notes does not go on with pairs"
    assert f"batch {code}: it is judged" in kb_review("batch", "--all")


def test_somebody_else_can_settle_a_pair_in_between(monkeypatch):
    qid, a, b = pair("one")
    code, _text, reply = drawn()
    judged(code, reply, {qid: "a: newer"})
    check = word(kb_review(*ALL))

    def by_hand(_todo) -> None:
        supersede(a, new_item_id=b, reason="by hand")

    monkeypatch.setattr(review_pairs, "_overrule_the_night", by_hand)
    done = kb_review(*ALL, "--apply", "--check", check)
    assert "1 pair changed by somebody else at the same time and left alone." in done
    assert heir(b)[0] == "active" and heir(a) == ("superseded", b, "by hand")


def test_the_day_of_a_note_is_the_day_on_which_it_was_said():
    """Notes from before 26 December 2026 do not know it. There the arrival of their text says it
    better than the night in which it was read, which could be a week later."""
    known = note("known", said_at="2026-08-04T23:30:00+00:00")[0]
    arrived, qid = note("arrived")
    text = ingest_queue.enqueue("acme", "some conversation").id
    change("UPDATE ingest_queue SET created_at = '2026-09-10T08:00Z' WHERE id = %s", text)
    change(
        "UPDATE review_queue SET detail = detail || jsonb_build_object('ingest_queue_id', %s::int) "
        "WHERE id = %s",
        text,
        qid,
    )
    days = {item: found.day for item, found in review_batch_text.notes([known, arrived]).items()}
    assert days == {known: "2026-08-04", arrived: "2026-09-10"}
