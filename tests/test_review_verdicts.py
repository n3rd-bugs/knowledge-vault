"""What a strong model said about a batch of machine notes (kbcore.review_verdicts), carried out
and taken back. Real DB in kb_test; no model is called anywhere here, an answer is a text."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from kbcore import (
    consolidation,
    db,
    llm,
    review,
    review_apply,
    review_apply_rails,
    review_apply_rows,
    review_batch,
    review_batch_report,
    review_expire,
    review_rejects,
    review_triage,
    review_verdicts,
    scope,
    triage_rest,
)
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.supersede import supersede
from kbmcp.tools_batches import USUAL
from tests.review_batch_notes import (
    answer,
    carried_out,
    close_to_x,
    everything,
    handed_out,
    note,
    row,
    shown,
    stamps,
    status,
    verdict,
)

pytestmark = pytest.mark.usefixtures("kb")

A_SECRET = "ghp_" + "0" * 36


@pytest.fixture(autouse=True)
def _knobs(monkeypatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "kb_review_batch_max", 200)
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    yield


def _batch() -> str:
    return review_batch.open_batch().code


def _pair(tag: str, axis: int) -> tuple[tuple[int, int], tuple[int, int]]:
    """An older note and a newer one that is close to it, and to no note on another axis."""
    older, newer = note(f"{tag}, older"), note(f"{tag}, newer")
    for item, _qid in (older, newer):
        close_to_x(item, 0.0, axis)
    return older, newer


def _origin(item_id: int) -> list[int]:
    """The notes that this one was folded into."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT dst_id FROM relations WHERE src_id = %s AND rel = 'derived_from'", (item_id,)
        ).fetchall()
    return [dst for (dst,) in rows]


# --- the row of a kept note ----------------------------------------------------


def test_a_kept_row_closes_and_the_undo_of_its_batch_opens_it_again():
    item, qid = note("kept")
    _other, q_other = note("other")
    verdict(qid, "reject_noise")  # the local model thought otherwise
    assert review_apply_rows.close_kept(qid, "7f3a12", "batch: sonnet")
    assert review_apply_rows.close_kept(q_other, "aaaaaa", "batch: sonnet")
    assert not review_apply_rows.close_kept(qid, "7f3a12", "batch: sonnet"), "closed already"

    resolved, detail = row(qid)
    stamp = detail["auto_resolution"]
    assert resolved and (stamp["kind"], stamp["batch"]) == ("batch_kept", "7f3a12")
    assert stamp["by"] == "batch: sonnet" and stamp["at"]
    assert status(item) == ("active", "unverified"), "a kept note is not a confirmed one"

    assert review_apply.undo_auto_applied(batch="7f3a12", dry_run=True) == [qid]
    assert review_apply.undo_auto_applied(batch="7f3a12") == [qid]
    assert row(qid)[0] is False and row(q_other)[0] is True
    assert status(item) == ("active", "unverified")
    assert review_apply.undo_auto_applied(batch="7f3a12") == []
    assert qid not in {r.qid for r in review_apply_rails.candidates()}, "the night leaves it alone"


def test_a_stored_verdict_names_the_model_that_gave_it():
    _item, qid = note("judged")
    assert review_triage.store_triage(qid, {"action": "keep"}, model="sonnet")
    assert row(qid)[1]["triage"]["model"] == "sonnet"
    assert review_triage.store_triage(qid, {"action": "keep"})
    assert row(qid)[1]["triage"]["model"] == settings.kb_extract_model


# --- reading an answer ---------------------------------------------------------


def test_a_line_that_cannot_be_used_leaves_only_its_own_row_open():
    for n in range(50):
        note(f"n{n}")
    code = _batch()
    qids = {stamp["n"]: stamp["qid"] for stamp in stamps(code).values()}
    lines = {n: f"{n} keep" for n in qids}
    lines[2] = "2 keep\n2 noise: or is it"
    lines[3] = "3 perhaps"
    lines[4] = "4 dup a: there is no a"
    lines[5] = "5 noise"
    del lines[6]
    lines[7] = "7  Noise :  empty"
    text = "\n\n".join(["These are my verdicts.", "```", f"Batch {code.upper()}", *lines.values()])
    found = review_verdicts.check(f"{text}\n```\n", code)
    assert found.unusable == {
        2: "answered twice",
        3: "an unknown word",
        4: "a letter that its note does not have",
        5: "no reason given",
    }
    todo = review_verdicts.plan(found, "sonnet")
    assert todo.untouched == {**dict.fromkeys(found.unusable.values(), 1), "no answer": 1}
    assert review_verdicts.apply(todo) == 0
    assert {n for n, qid in qids.items() if not row(qid)[0]} == {2, 3, 4, 5, 6}
    assert all("verdict" not in stamps(code)[i] for i, s in stamps(code).items() if 2 <= s["n"] < 7)


def test_small_slips_in_the_form_are_read():
    for n in range(6):
        note(f"n{n}")
    code = _batch()
    text = [f"Batch: {code}:", "1. keep", "2: noise: empty", "3) old - is over"]
    text += ["4 WRONG \u2014 q says no", "5 keep :", "6  confirm:the only one"]
    found = review_verdicts.check("\n".join(text), code)
    assert [tuple(found.said[n])[:2] for n in range(1, 7)] == [
        ("keep", ""),
        ("noise", "empty"),
        ("old", "is over"),
        ("wrong", "q says no"),
        ("keep", ""),
        ("confirm", "the only one"),
    ]
    for line in ("1 old-fashioned", "1 noisekeep", "1, keep", "1-6 keep", "1 keep it"):
        with pytest.raises(InvalidOperation, match="1 of the 1 lines cannot be used"):
            review_verdicts.check(f"batch {code}\n{line}")


def test_an_answer_for_something_else_or_without_sense_changes_nothing():
    for n in range(9):
        note(f"n{n}")
    code = _batch()
    good = answer(code)
    before = everything()
    for text, why in (
        ("1 keep", 'no line "batch CODE"'),
        (good.replace(code, "000000"), "there is no batch 000000"),
        (f"{good}\n10 keep", f"number 10, but batch {code} has the numbers 1 to 9"),
        (f"{good}\n{'9' * 5000} keep", "more than nine digits"),
        (f"batch {code}\n```", "no verdicts"),
        (good.replace("\n1 keep", "\n1 perhaps"), "1 of the 9 lines .* for example '1 perhaps'"),
        (f"{good}\nthat is all\nreally", "2 of the 11 lines .* for example 'that is all'"),
    ):
        with pytest.raises(InvalidOperation, match=why):
            review_verdicts.check(text)
    with pytest.raises(InvalidOperation, match=f"is for batch {code}, not for aaaaaa"):
        review_verdicts.check(good, "aaaaaa")
    review_verdicts.check(f"{good}\nthat is all")  # one line in ten may say nothing
    assert everything() == before


@pytest.mark.parametrize(
    ("number", "why"), [("0000000010", "more than nine digits"), ("1", "10 of the 11 lines")]
)
def test_repeated_lines_cannot_hide_a_bad_number(number, why):
    note("one")
    note("two")
    code = _batch()
    before = everything()
    with pytest.raises(InvalidOperation, match=why):
        carried_out(f"batch {code}\n" + "2 keep\n" * 10 + f"{number} noise: empty")
    assert everything() == before


def test_two_rows_with_the_same_number_refuse_the_answer():
    _item, first = note("first")
    _item, second = note("second")
    code = _batch()
    with db.transaction() as conn:
        review_batch.stamp_rows(conn, code, {first: {"n": 1}, second: {"n": 1}})
    with pytest.raises(InvalidOperation, match="same number"):
        review_verdicts.check(f"batch {code}\n1 noise: empty")


def test_a_batch_takes_one_answer_and_for_a_week():
    _item, first = note("first")
    code = _batch()
    handed_out(code, hours_ago=8 * 24)
    with pytest.raises(InvalidOperation, match="more than a week old"):
        review_verdicts.check(answer(code))
    handed_out(code, hours_ago=6 * 24)
    carried_out(answer(code))
    with pytest.raises(InvalidOperation, match="finished already"):
        review_verdicts.check(answer(code))
    second, qid = note("second")
    note("third")
    code = _batch()
    assert stamps(code)[second]["qid"] == qid
    review_apply_rows.close_kept(qid, code, "batch: sonnet")  # cut off after its first row
    review_apply.undo_auto_applied(batch=code)
    with pytest.raises(InvalidOperation, match="was taken back"):
        review_verdicts.check(answer(code))
    assert row(first)[0] is True


def test_the_sixth_confirm_counts_as_keep():
    items = dict(note(f"n{n}") for n in range(7))
    code = _batch()
    assert carried_out(answer(code, others="confirm: useful")) == 0
    marked = [qid for qid in items.values() if "confirm" in row(qid)[1]]
    kept = [qid for qid in items.values() if row(qid)[0]]
    assert len(marked) == 5 and len(kept) == 2 and not set(marked) & set(kept)
    words = {stamp["qid"]: stamp["verdict"] for stamp in stamps(code).values()}
    assert {words[qid] for qid in kept} == {"keep"}


def test_the_name_of_the_judge_is_a_plain_word():
    note("n")
    said = review_verdicts.check(answer(_batch()))
    assert review_verdicts.plan(said, " Opus-4.6 ").by == "opus-4.6"
    for name in ("", "two words", "x" * 41, "a;b", "a\nb"):
        with pytest.raises(InvalidOperation, match="the judge's name"):
            review_verdicts.plan(said, name)


# --- the known answers ---------------------------------------------------------


@pytest.mark.parametrize(
    ("thrown", "of", "refused"),
    [
        *[(7, 10, True), (6, 10, False), (5, 10, False), (4, 10, False)],
        *[(4, 5, True), (3, 5, False), (3, 3, True), (2, 2, False)],
    ],
)
def test_a_reader_that_throws_out_most_of_what_a_person_kept_is_refused(
    thrown, of, refused, monkeypatch
):
    """What one good reader keeps, another throws out in up to 30 of 100 cases."""
    monkeypatch.setattr(review_batch, "KNOWN_ONE_IN", 2)  # as many known answers as questions
    confirmed = []
    for n in range(of):
        item, qid = note(f"confirmed {n}")
        review.promote(qid)
        confirmed.append(item)
    opened = [note(f"open {n}")[0] for n in range(2 * of)]
    code = _batch()
    assert set(stamps(code)) == {*confirmed, *opened}
    # The words for a known row have no effect on it, whatever they are.
    words = dict.fromkeys(confirmed[:thrown], "noise: says nothing")
    words |= dict.fromkeys(confirmed[thrown:], "confirm: right")
    before = everything()
    if refused:
        said = f"threw out {thrown} of {of} notes that a person or an earlier batch had kept"
        with pytest.raises(InvalidOperation, match=said):
            carried_out(answer(code, words))
        assert everything() == before
        return
    todo = review_verdicts.plan(review_verdicts.check(answer(code, words)), "sonnet")
    assert todo.known == {("person", "keep"): (of - thrown, of)}
    doubt = f"It threw out {thrown} of {of} notes that were kept before"
    assert (doubt in review_batch_report.preview(todo)) == (thrown >= 3 and thrown * 2 >= of)
    assert not todo.confirm
    assert review_verdicts.apply(todo) == 0
    for item in confirmed:
        assert status(item) == ("active", "verified")
        qid = stamps(code)[item]["qid"]
        assert set(row(qid)[1]) == {"rejected_count", "promoted", "batches"} and row(qid)[0]
    assert all(row(stamps(code)[item]["qid"])[0] for item in opened)


@pytest.mark.parametrize("kept", [4, 5, 6])
def test_a_reader_that_keeps_most_known_rejects_gets_a_warning(kept, monkeypatch):
    monkeypatch.setattr(review_batch, "KNOWN_ONE_IN", 2)
    gone = [note(f"earlier {n}")[0] for n in range(3)]
    carried_out(answer(_batch(), others="noise: empty"))
    for n in range(3):
        item, qid = note(f"rejected {n}")
        review.reject(qid)
        gone.append(item)
    for n in range(14):
        review.promote(note(f"confirmed {n}")[1])
    for n in range(20):
        note(f"open {n}")
    code = _batch()
    words = dict.fromkeys(gone[kept:], "noise: empty")
    todo = review_verdicts.plan(review_verdicts.check(answer(code, words)), "sonnet")
    warning = f"It kept {kept} of 6 notes"
    assert (warning in review_batch_report.preview(todo)) == (kept >= 5)
    assert review_verdicts.apply(todo) == 0
    assert (warning in review_batch_report.result(code)) == (kept >= 5)


@pytest.mark.parametrize("size", [50, USUAL])
def test_a_batch_of_a_chat_is_small_but_a_bad_reader_is_refused_there_too(size):
    """One note in ten is a known one, and two of three of those were kept before. Two of them
    thrown out can be a difference of opinion."""
    for n in range(8):
        review.promote(note(f"confirmed {n}")[1])
        review.reject(note(f"rejected {n}")[1])
    for n in range(size):
        note(f"open {n}")
    code = review_batch.open_batch(size).code
    confirmed = [i for i, stamp in stamps(code).items() if stamp.get("expect") == "keep"]
    assert len(stamps(code)) >= size and len(confirmed) in (4, 7)
    two = review_verdicts.check(answer(code, dict.fromkeys(confirmed[:2], "noise: empty")))
    review_verdicts.plan(two, "haiku")
    everything_out = review_verdicts.check(answer(code, others="noise: empty"))
    with pytest.raises(InvalidOperation, match="notes that a person or an earlier batch had kept"):
        review_verdicts.plan(everything_out, "haiku")


def test_the_second_batch_is_measured_by_the_first():
    """Nobody has to confirm notes for that. A batch that was taken back says nothing."""
    kept = [note(f"kept {n}")[0] for n in range(6)]
    first = _batch()
    assert carried_out(answer(first)) == 0
    for n in range(60):
        note(f"open {n}")
    second = _batch()
    known = {i: (s["expect"], s["judge"]) for i, s in stamps(second).items() if "expect" in s}
    assert len(known) >= 4 and known == dict.fromkeys(known, ("keep", "batch"))
    assert set(known) <= set(kept)
    everything_out = answer(second, others="old: that day is over")
    with pytest.raises(InvalidOperation, match="an earlier batch had kept") as refused:
        review_verdicts.plan(review_verdicts.check(everything_out), "haiku")
    assert "may have kept too much (kb review batches)" in str(refused.value)
    todo = review_verdicts.plan(review_verdicts.check(answer(second)), "haiku")
    assert todo.known == {("batch", "keep"): (len(known), len(known))}
    review_apply.undo_auto_applied(batch=first)
    assert not any("expect" in s for s in stamps(_batch_of_others(second)).values())


def _batch_of_others(code: str) -> str:
    """Another batch, as a day later."""
    handed_out(code, hours_ago=25)
    return review_batch.open_batch(60).code


def test_a_batch_that_is_taken_back_measures_nobody_any_more():
    """Its notes may be in the next batch already, as known ones."""
    for n in range(6):
        note(f"kept {n}")
    first = _batch()
    assert carried_out(answer(first)) == 0
    for n in range(60):
        note(f"open {n}")
    second = _batch()
    known = [i for i, stamp in stamps(second).items() if "expect" in stamp]
    review_apply.undo_auto_applied(batch=first)
    said = answer(second, dict.fromkeys(known, "noise: says nothing"))
    todo = review_verdicts.plan(review_verdicts.check(said), "opus")
    assert len(known) >= 4 and todo.known == {}
    assert review_verdicts.apply(todo) == 0
    assert review_batch_report._read(second)[0].known == {}, "and the table says the same"


def test_what_the_local_model_kept_refuses_nobody():
    kept = [note(f"kept {n}") for n in range(6)]
    for _item, qid in kept:
        verdict(qid, "keep")
        review.resolve_review(qid)
    for n in range(60):
        note(f"open {n}")
    everything_out = review_verdicts.check(answer(_batch(), others="noise: empty"))
    todo = review_verdicts.plan(everything_out, "sonnet")
    ((judge, right),) = todo.known.items()
    assert judge == ("model", "keep") and right[0] == 0 and right[1] >= 4


@pytest.mark.parametrize("kept", [0, 2, 3])
def test_where_nothing_could_refuse_a_bad_reader_the_owner_is_told(kept):
    """A reader that throws out everything agrees with whatever was thrown out before, also with
    its own first batch. Added up, that looked like the best of all readers."""
    for n in range(kept):
        review.promote(note(f"confirmed {n}")[1])
    for n in range(8):
        review.reject(note(f"rejected {n}")[1])
    for n in range(60):
        note(f"open {n}")
    code = _batch()
    everything_out = review_verdicts.check(answer(code, others="noise: empty"))
    doubt = "so nothing refuses a bad reader here: look at some of these notes."
    if kept == 3:
        with pytest.raises(InvalidOperation, match="threw out 3 of 3 notes") as refused:
            review_verdicts.plan(everything_out, "haiku")
        assert "kept too much" not in str(refused.value), "all of them are a person's"
        good = review_verdicts.plan(review_verdicts.check(answer(code)), "sonnet")
        assert doubt not in review_batch_report.preview(good)
        return
    todo = review_verdicts.plan(everything_out, "haiku")
    known = [word for word in review_batch_report.preview(todo).splitlines() if "Known" in word]
    of_kept = f"0 of {kept} kept and " if kept else ""
    assert re.fullmatch(rf"Known answers: a person's {of_kept}(\d) of \1 turned down", known[0])
    assert doubt in review_batch_report.preview(todo)
    review_verdicts.apply(todo)
    assert doubt in review_batch_report.result(code), "later batches have no dry run"


def test_an_answer_whose_numbers_slipped_shows_in_the_known_rows():
    """What the local model settled is only counted: its verdicts are no truth."""
    gone, q_gone = note("gone")
    verdict(q_gone, "reject_noise")
    assert review_apply.auto_apply_rejects()["applied_noise"] == 1
    for n in range(20):
        note(f"open {n}")
    code = _batch()
    assert stamps(code)[gone]["expect"] == "gone"
    todo = review_verdicts.plan(review_verdicts.check(answer(code)), "sonnet")
    assert todo.known == {("model", "gone"): (0, 1)}
    todo = review_verdicts.plan(review_verdicts.check(answer(code, {gone: "old: x"})), "sonnet")
    assert todo.known == {("model", "gone"): (1, 1)}
    review_verdicts.apply(todo)
    assert status(gone)[0] == "archived"
    assert row(q_gone)[1]["auto_resolution"].get("by") is None, "still the night's work"


# --- what each word does -------------------------------------------------------


def _with_every_word() -> tuple[str, dict[str, tuple[int, int]], str]:
    """A batch and an answer in which every word stands once: the code, the notes by word and
    the answer. The note that the copy is folded into is "keep"."""
    keep, dup = _pair("pair", axis=1)
    notes = {"keep": keep, "dup": dup}
    notes |= {word: note(word) for word in ("noise", "wrong", "old", "confirm")}
    code = _batch()
    words = {notes[word][0]: f"{word}: the reason" for word in ("noise", "wrong", "old", "confirm")}
    return code, notes, answer(code, {**words, dup[0]: "dup a: says the same"})


def test_the_dry_run_writes_nothing():
    _code, _notes, text = _with_every_word()
    before = everything()
    todo = review_verdicts.plan(review_verdicts.check(text), "sonnet")
    assert (len(todo.go.retire), len(todo.keep), len(todo.confirm)) == (4, 1, 1)
    assert everything() == before


def test_what_each_word_does():
    code, notes, text = _with_every_word()
    with db.connect() as conn:
        bodies = conn.execute("SELECT id, body FROM items ORDER BY id").fetchall()
    assert carried_out(text) == 0

    assert {word: status(item) for word, (item, _qid) in notes.items()} == {
        "keep": ("active", "unverified"),
        "dup": ("duplicate", "unverified"),
        "noise": ("archived", "unverified"),
        "wrong": ("archived", "unverified"),
        "old": ("archived", "unverified"),
        "confirm": ("active", "unverified"),
    }, "no word confirms a note"
    assert _origin(notes["dup"][0]) == [notes["keep"][0]]
    with db.connect() as conn:
        assert conn.execute("SELECT id, body FROM items ORDER BY id").fetchall() == bodies

    for word, (item, qid) in notes.items():
        resolved, detail = row(qid)
        assert resolved is (word != "confirm")
        stamp = stamps(code)[item]
        assert (stamp["verdict"], stamp["by"]) == (word, "sonnet") and stamp["done"]
        assert stamp["why"] == {"keep": "", "dup": "says the same"}.get(word, "the reason")
        if word == "confirm":
            assert detail["confirm"] == {
                "at": detail["confirm"]["at"],
                "by": "sonnet",
                "why": "the reason",
                "batch": code,
            }
            assert (detail["triage"]["action"], detail["triage"]["model"]) == ("keep", "sonnet")
            continue
        closed = detail["auto_resolution"]
        assert (closed["batch"], closed["by"]) == (code, "batch: sonnet")
        assert closed.get("action") == {"keep": None, "dup": "reject_duplicate"}.get(
            word, "reject_noise"
        )
    assert stamps(code)[notes["dup"][0]]["same_as"] == notes["keep"][0]


def test_a_reason_is_stored_without_secrets_and_short():
    item, _qid = note("n")
    code = _batch()
    carried_out(answer(code, {item: f"noise: holds {A_SECRET} and {'more ' * 60}"}))
    why = stamps(code)[item]["why"]
    assert "ghp_" not in why and why.startswith("holds ") and len(why) == 120


def test_a_copy_of_a_copy_goes_into_the_note_that_stays():
    z, y, x = note("z"), note("y"), note("x")
    for (item, _qid), cosine in ((z, 1.0), (y, 0.951), (x, 0.809)):  # 18 degrees from each other
        close_to_x(item, cosine)
    code = _batch()
    assert stamps(code)[x[0]]["near"] == {"a": y[0], "b": z[0]}
    assert carried_out(answer(code, {y[0]: "dup a: same", x[0]: "dup a: same"})) == 0
    assert [status(item)[0] for item, _qid in (z, y, x)] == ["active", "duplicate", "duplicate"]
    assert _origin(y[0]) == _origin(x[0]) == [z[0]]


def test_no_note_is_folded_into_one_that_is_on_its_way_out():
    going, copy_of_going = _pair("going", axis=1)
    doomed, copy_of_doomed = _pair("doomed", axis=2)
    verdict(doomed[1], "reject_noise")  # the night takes it out: nobody was shown it
    saved, copy_of_saved = _pair("saved", axis=3)
    verdict(saved[1], "reject_noise")
    shown(saved[0])  # so the night does not, and this batch keeps it
    code = _batch()
    assert doomed[0] not in stamps(code)
    copies = (copy_of_going, copy_of_doomed, copy_of_saved)
    words = {item: "dup a: same" for item, _qid in copies}
    todo = review_verdicts.plan(
        review_verdicts.check(answer(code, {**words, going[0]: "noise: empty"})), "sonnet"
    )
    assert todo.untouched == {"the other copy is itself rejected as noise": 2}
    review_verdicts.apply(todo)
    assert [status(item)[0] for item, _qid in copies] == ["active", "active", "duplicate"]
    assert [row(qid)[0] for _item, qid in copies] == [False, False, True]
    assert status(saved[0])[0] == "active" and status(going[0])[0] == "archived"


# --- something else happens meanwhile ------------------------------------------


def test_what_somebody_else_settled_meanwhile_is_left_as_it_is():
    names = ("confirmed", "rejected", "replaced", "folded", "disputed", "left")
    notes = {name: note(name) for name in names}
    code = _batch()
    review.promote(notes["confirmed"][1])
    review.reject(notes["rejected"][1])
    supersede(notes["replaced"][0], reason="wrong", new_body="better")
    consolidation.mark_duplicate(notes["folded"][0], notes["left"][0])
    pair = {"a_id": notes["disputed"][0], "b_id": notes["left"][0]}
    review.queue_review(notes["left"][0], "contradiction", pair)
    before = {name: (status(item), row(qid)[0]) for name, (item, qid) in notes.items()}
    text = answer(code, others="noise: empty")
    todo = review_verdicts.plan(review_verdicts.check(text), "sonnet")
    assert todo.untouched == {
        "settled by somebody else meanwhile": 4,
        "in an open contradiction": 2,
    }
    assert review_verdicts.apply(todo) == 0
    after = {name: (status(item), row(qid)[0]) for name, (item, qid) in notes.items()}
    assert after == before


def test_a_note_that_changes_in_the_last_moment_is_counted():
    names = ("noise", "keep", "confirm", "other")
    notes = {name: note(name) for name in names}
    code = _batch()
    words = {notes[name][0]: f"{name}: x" for name in names[:3]}
    todo = review_verdicts.plan(review_verdicts.check(answer(code, words)), "sonnet")
    for name in names[:3]:
        review.promote(notes[name][1])
    assert review_verdicts.apply(todo) == 3
    assert [status(notes[n][0]) for n in names[:3]] == [("active", "verified")] * 3
    assert "confirm" not in row(notes["confirm"][1])[1] and row(notes["other"][1])[0]


@pytest.mark.parametrize("cut_at", ["a claim", "a fold", "a kept row", "the question"])
def test_a_run_that_was_cut_off_can_be_repeated(cut_at, monkeypatch):
    """Whatever it was doing: the second run ends where an uncut one ends (compare
    test_what_each_word_does), and the undo takes back the work of both."""
    code, notes, text = _with_every_word()

    def power_cut(*_args, **_kwargs):
        raise KeyboardInterrupt

    module, name = {
        "a claim": (review_apply, "_canonical_still_active"),  # the row of the copy is stamped
        "a fold": (review, "resolve_review"),  # the copy is folded, its row is open
        "a kept row": (review_verdicts, "close_kept"),
        "the question": (review_triage, "store_triage"),
    }[cut_at]
    with monkeypatch.context() as patch:
        patch.setattr(module, name, power_cut)
        with pytest.raises(KeyboardInterrupt):
            carried_out(text)
    assert not row(notes["confirm"][1])[1].get("confirm")
    assert not any("done" in stamp for stamp in stamps(code).values())
    assert (status(notes["dup"][0])[0] == "duplicate") is (cut_at != "a claim")

    assert carried_out(text) == 0
    ends = {word: (status(item)[0], row(qid)[0]) for word, (item, qid) in notes.items()}
    assert ends == {
        "keep": ("active", True),
        "dup": ("duplicate", True),
        "noise": ("archived", True),
        "wrong": ("archived", True),
        "old": ("archived", True),
        "confirm": ("active", False),
    }
    assert row(notes["confirm"][1])[1]["confirm"]["why"] == "the reason"
    assert len(review_apply.undo_auto_applied(batch=code)) == 5
    assert {status(item)[0] for item, _qid in notes.values()} == {"active"}


# --- the undo, and the night ---------------------------------------------------


def test_the_undo_takes_back_one_batch_and_nothing_else():
    by_night, q_night = note("by night")
    verdict(q_night, "reject_noise")
    assert review_apply.auto_apply_rejects()["applied_noise"] == 1
    other, q_other = note("another batch")
    code_other = _batch()
    carried_out(answer(code_other, {other: "noise: empty"}))
    code, notes, text = _with_every_word()
    before = {name: status(item) for name, (item, _qid) in notes.items()}
    carried_out(text)

    undone = review_apply.undo_auto_applied(batch=code)
    assert set(undone) == {qid for word, (_i, qid) in notes.items() if word != "confirm"}
    assert {name: status(item) for name, (item, _qid) in notes.items()} == before
    for _item, qid in notes.values():
        resolved, detail = row(qid)
        assert not resolved and "confirm" not in detail
    assert status(by_night)[0] == status(other)[0] == "archived"
    assert row(q_night)[0] and row(q_other)[0]
    assert review_apply.undo_auto_applied(batch=code) == []


@pytest.mark.parametrize("judged_before", [False, True])
def test_the_undo_takes_the_verdict_of_a_note_worth_a_yes_too(judged_before):
    """It stood there as "keep", so the local model was not asked any more, and an old row went
    away as kept: the judgement that was taken back went on working."""
    item, qid = note("n")
    if judged_before:
        verdict(qid, "reject_noise", days_old=20)
        shown(item)  # so the night leaves it to the owner, and a batch may have it
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET created_at = now() - interval '90 days'")
    code = _batch()
    carried_out(answer(code, {item: "confirm: useful"}))
    review_apply.undo_auto_applied(batch="ffffff")
    assert row(qid)[1]["triage"]["batch"] == row(qid)[1]["confirm"]["batch"] == code
    review_apply.undo_auto_applied(batch=code)
    resolved, detail = row(qid)
    assert not resolved and not {"confirm", "triage"} & set(detail)
    assert [r["queue_id"] for r in triage_rest.pending_triage(10)] == [qid]
    assert review_expire.expire_quiet_rows(30, dry_run=True)["expired"] == 0


def test_the_undo_since_a_time_takes_the_marks_of_its_batches_too():
    before, q_before = note("before")
    carried_out(answer(_batch(), {before: "confirm: x"}))
    since = datetime.now(UTC)
    yes, q_yes = note("yes")
    _kept, q_kept = note("kept")
    carried_out(answer(_batch(), {yes: "confirm: x"}))
    assert review_apply.undo_auto_applied(since=since) == [q_kept]
    assert "confirm" in row(q_before)[1] and "confirm" not in row(q_yes)[1]


def test_the_night_does_not_carry_out_an_old_verdict_after_the_undo(monkeypatch):
    items = dict(note(f"n{n}") for n in range(3))
    for qid in items.values():
        verdict(qid, "reject_noise")
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", False)  # else they are not in a batch
    code = _batch()
    gone, _kept, yes = items
    carried_out(answer(code, {gone: "noise: x", yes: "confirm: x"}))
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    assert review_apply_rails.candidates() == [], "and not the one that waits for a yes"
    review_apply.undo_auto_applied(batch=code)
    assert review_apply_rails.candidates() == []
    assert review_apply.auto_apply_rejects()["applied_noise"] == 0
    assert {status(item)[0] for item in items} == {"active"}

    # The owner may judge them again: then the undo of that batch works as well.
    handed_out(code, hours_ago=25)
    again = _batch()
    assert set(stamps(again)) == set(items)
    carried_out(answer(again, {gone: "old: x"}))
    assert status(gone)[0] == "archived"
    assert set(review_apply.undo_auto_applied(batch=again)) == set(items.values())
    assert review_apply_rails.candidates() == [] and status(gone)[0] == "active"


def test_the_night_asks_the_local_model_nothing_about_a_judged_note():
    _code, notes, text = _with_every_word()
    asked = {r["queue_id"] for r in triage_rest.pending_triage(100)}
    assert asked == {qid for _item, qid in notes.values()}
    carried_out(text)
    assert triage_rest.pending_triage(100) == []


def test_the_night_waits_for_a_batch_for_one_day():
    item, reject = note("reject")
    _other, quiet = note("quiet")
    code = _batch()
    verdict(reject, "reject_noise")
    verdict(quiet, "keep")
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET created_at = now() - interval '31 days'")
    handed_out(code, hours_ago=23)
    assert review_apply.auto_apply_rejects(dry_run=True)["applied_noise"] == 0
    assert review_expire.expire_quiet_rows(30, dry_run=True)["expired"] == 0

    # Even if the night picked both rows before the batch reserved them.
    assert review_apply._claim(reject, {}) is None
    with db.transaction() as conn:
        values = {"ids": [quiet], "days": 30, "at": datetime.now(UTC).isoformat()}
        assert not conn.execute(review_expire._CLOSE_SQL, values).fetchall()
    assert status(item)[0] == "active" and not row(quiet)[0]

    handed_out(code, hours_ago=25)
    assert review_apply.auto_apply_rejects()["applied_noise"] == 1
    assert review_expire.expire_quiet_rows(30)["expired"] == 1


def test_a_note_worth_a_yes_does_not_expire():
    """Its stored "keep" alone would let the row go: this very night, if the note is old."""
    yes, q_yes = note("yes")
    carried_out(answer(_batch(), {yes: "confirm: x"}))
    _other, q_other = note("kept by the local model")
    verdict(q_other, "keep")
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET created_at = now() - interval '90 days'")
    assert review_expire.expire_quiet_rows(30)["expired"] == 1
    assert row(q_other)[0] and not row(q_yes)[0]


def test_the_night_does_not_write_over_a_note_worth_a_yes(monkeypatch):
    """It picks hundreds of rows at once and judges for an hour. The answer of a batch comes in
    between, and the night then archived the note that the owner should have been asked about."""
    notes = dict(note(f"n{n}") for n in range(2))
    seen: list[int] = []

    def judge(item, *_a):
        if not seen:  # the other row waits its turn while the owner's batch comes back
            (yes,) = set(notes) - {item["id"]}
            assert carried_out(answer(_batch(), {yes: "confirm: a real find"})) == 0
            seen.append(yes)
        return {"action": "reject_noise", "dup_of": None, "rationale": "small talk"}

    monkeypatch.setattr(llm, "triage_extraction", judge)
    review_triage.run_triage(10)
    (yes,) = seen
    resolved, detail = row(notes[yes])
    assert not resolved and detail["confirm"]["why"] == "a real find"
    assert detail["triage"]["action"] == "keep"
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    monkeypatch.setattr(settings, "kb_auto_apply_cooling_days", 0)
    assert review_apply.auto_apply_rejects()["applied_noise"] == 0
    assert review_rejects.list_suggested_rejects() == [], "nor does the owner's bulk run"
    assert status(yes)[0] == "active"


def test_a_note_worth_a_yes_is_closed_only_by_its_number():
    """Its stored "keep" is one of the suggestions that `kb review apply-triage --all` applies."""
    yes, q_yes = note("yes")
    carried_out(answer(_batch(), {yes: "confirm: x"}))
    _other, q_other = note("kept by the local model")
    verdict(q_other, "keep")
    assert [qid for qid, _done in review_triage.apply_triage()] == [q_other]
    assert row(q_other)[0] and not row(q_yes)[0]
    review_triage.apply_triage(queue_ids=[q_yes])
    assert row(q_yes)[0]


# --- who may, and the switch ---------------------------------------------------


def test_zero_switches_the_verdicts_off_but_not_the_undo(monkeypatch):
    item, _qid = note("n")
    other, _ = note("other")
    code = _batch()
    carried_out(answer(code, {item: "noise: x"}))
    late, _ = note("late")
    open_code = _batch()
    monkeypatch.setattr(settings, "kb_review_batch_max", 0)
    with pytest.raises(InvalidOperation, match="KB_REVIEW_BATCH_MAX=0"):
        review_verdicts.check(answer(open_code))
    assert len(review_apply.undo_auto_applied(batch=code)) == 2
    assert status(item)[0] == status(other)[0] == status(late)[0] == "active"


def test_the_night_works_the_same_whatever_the_setting_says(monkeypatch):
    for action in ("keep", "reject_noise", None):
        _item, qid = note(f"judged {action}")
        if action:
            verdict(qid, action)
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET created_at = now() - interval '90 days'")
    reports = []
    for limit in (0, 200):
        monkeypatch.setattr(settings, "kb_review_batch_max", limit)
        reports.append(
            (
                review_apply.auto_apply_rejects(dry_run=True),
                review_expire.expire_quiet_rows(30, dry_run=True),
                triage_rest.pending_triage(10),
            )
        )
    assert reports[0] == reports[1]
    applied, expired, asked = reports[0]
    assert (applied["applied_noise"], expired["expired"], len(asked)) == (1, 1, 1)


def test_only_the_owner_carries_out_a_batch():
    note("n")
    text = answer(_batch())
    todo = review_verdicts.plan(review_verdicts.check(text), "sonnet")
    with scope.use_principal(scope.Principal(name="guest", is_owner=False)):
        for call in (lambda: review_verdicts.check(text), lambda: review_verdicts.apply(todo)):
            with pytest.raises(InvalidOperation, match="owner only"):
                call()
