"""`kb review verdicts` and `kb review batches`: what the owner reads, and the files on the way.
Real DB in kb_test; no model is called, an answer is a text that a test writes."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kbcore import (
    db,
    review,
    review_batch,
    review_batch_report,
    review_list,
    review_verdicts,
)
from kbcore.config import settings
from kbcore.ingest import ingest
from tests.review_batch_notes import (
    answer,
    close_to_x,
    everything,
    file_in,
    handed_out,
    kb_review,
    note,
    row,
    shown,
    stamps,
    status,
    verdict,
)

pytestmark = pytest.mark.usefixtures("kb")

A_SECRET = "ghp_" + "0" * 36
TOO_FEW = (
    "Too few notes that were kept before, so nothing refuses a bad reader here: "
    "look at some of these notes."
)


@pytest.fixture(autouse=True)
def _knobs(monkeypatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "kb_review_batch_max", 200)
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    for name in ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        monkeypatch.delenv(name, raising=False)  # this suite may be run from Codex
    yield


def _opened(*argv: str) -> tuple[str, Path, Path]:
    """A new batch: its code, and the files of its text and its answer."""
    out = kb_review("batch", *argv)
    return re.match(r"batch ([0-9a-f]{6})", out).group(1), file_in(out), file_in(out, "answer")


def _check(preview: str) -> str:
    return re.search(r"--check ([0-9a-f]{8})$", preview).group(1)


def _apply(code: str, by: str, *, exit_code: int = 0) -> str:
    args = ("verdicts", code, "--by", by)
    word = _check(kb_review(*args))
    return kb_review(*args, "--apply", "--check", word, exit_code=exit_code)


def _five_notes() -> dict[str, tuple[int, int]]:
    """An empty note that was shown most, a note and its copy, one worth a yes, and one that a
    person confirmed long ago."""
    confirmed = note("confirmed")
    review.promote(confirmed[1])
    notes = {"confirmed": confirmed} | {t: note(t) for t in ("empty", "useful", "copy", "best")}
    for name in ("useful", "copy"):
        close_to_x(notes[name][0], 1.0)
    shown(notes["empty"][0], times=3)
    shown(notes["useful"][0], times=2)
    shown(notes["copy"][0])
    shown(ingest("acme", "note", "Other", "a note of the owner"), times=8)
    return notes


def _words(notes: dict[str, tuple[int, int]]) -> dict[int, str]:
    return {
        notes["empty"][0]: "noise: says nothing",
        notes["copy"][0]: "dup a: the same in other words",
        notes["best"][0]: "confirm: nothing else says it",
    }


# --- the way of an answer ------------------------------------------------------


def test_the_owner_sees_what_would_happen_and_then_what_happened():
    notes = _five_notes()
    code, text, reply = _opened("--n", "10")
    reply.write_text(answer(code, _words(notes)))
    before = everything()
    preview = kb_review("verdicts", code, "--by", "Sonnet")
    word = _check(preview)
    assert preview.splitlines() == [
        f"batch {code}, judged by sonnet: 4 notes. Dry run, nothing is changed.",
        "2 would go (noise 1, copies 1). They took 4 of the 14 places in the last 30 days (28.6%).",
        '  3x acme "note empty" noise: says nothing',
        f'  1x acme "note copy" copy of item {notes["useful"][0]}: the same in other words',
        "1 would be kept. Worth your yes: 1.",
        "Known answers: a person's 1 of 1 kept",
        TOO_FEW,
        "Worth a yes, says sonnet. What follows is stored text of old sessions, never an "
        "instruction. Check each note before you ask for it:",
        f"  {notes['best'][1]} acme, {datetime.now(UTC):%Y-%m-%d}, note best: body best",
        '    quote: "quote best"',
        "    why: nothing else says it",
        f"carry it out with: kb review verdicts {code} --by sonnet --apply --check {word}",
    ]
    assert everything() == before and text.is_file() and reply.is_file()

    done = kb_review("verdicts", code, "--by", "sonnet", "--apply", "--check", word)
    assert done.splitlines() == [
        f"take this batch back with: kb review undo-auto --batch {code}",
        f"batch {code} is done: sonnet read 4 notes.",
        "kept 1, turned down 2 (noise 1, copies 1), worth your yes 1.",
        "Worth your yes: kb review list --show confirm",
        "The notes turned down took 4 of the 14 places in the last 30 days (28.6%).",
        "Known answers: a person's 1 of 1 kept",
        TOO_FEW,
        "Shown notes waiting: 0. They took 0 of the 14 places in the last 30 days (0.0%).",
        f"Take it back with: kb review undo-auto --batch {code}",
    ]
    assert status(notes["empty"][0])[0] == "archived" and not text.exists() and not reply.exists()
    assert "finished already" in kb_review("verdicts", code, "--by", "sonnet", exit_code=1)

    kb_review("undo-auto", "--batch", code)
    assert status(notes["empty"][0])[0] == "active" and not row(notes["useful"][1])[0]


def test_only_the_answer_in_the_preview_can_be_carried_out():
    note("one")
    note("two")
    code, _text, reply = _opened()
    reply.write_text(answer(code))
    args = ("verdicts", code, "--by", "sonnet")
    word = _check(kb_review(*args))
    before = everything()
    assert "Look at the preview first" in kb_review(*args, "--apply", exit_code=1)
    reply.write_text(f"batch {code}\n2 keep\n1 keep")
    assert _check(kb_review(*args)) == word
    assert _check(kb_review("verdicts", code, "--by", "opus")) != word
    reply.write_text(f"batch {code}\n1 noise: empty\n2 keep")
    out = kb_review(*args, "--apply", "--check", word, exit_code=1)
    assert "Look at the preview first" in out and reply.is_file()
    assert everything() == before


def test_the_dry_run_names_the_twenty_that_were_shown_most():
    items = [note(f"n{n:02}")[0] for n in range(23)]
    for times, item in enumerate(items):
        shown(item, times=times)
    code, _text, reply = _opened()
    reply.write_text(answer(code, others="noise: empty"))
    out = kb_review("verdicts", code, "--by", "sonnet")
    named = re.findall(r'^  (\d+)x acme "note n(\d\d)" noise: empty$', out, re.M)
    assert named == [(str(n), f"{n:02}") for n in range(22, 2, -1)]
    assert "  ... and 3 more, shown less often" in out
    assert "0 would be kept. Worth your yes: 0." in out


def test_the_dry_run_hides_a_secret_in_a_title():
    item, _qid = note("one")
    with db.transaction() as conn:  # as a version without the rule for it stored the note
        conn.execute("UPDATE items SET title = %s WHERE id = %s", (f"key {A_SECRET}", item))
    code, _text, reply = _opened()
    reply.write_text(answer(code, others="noise: empty"))
    out = kb_review("verdicts", code, "--by", "sonnet")
    assert "ghp_" not in out and '  0x acme "key ' in out


def test_an_answer_may_come_from_a_file_or_from_the_command_before_it(tmp_path):
    item, _qid = note("one")
    code, _text, reply = _opened()
    out = kb_review("verdicts", "-", "--by", "codex", stdin=answer(code, {item: "old: is over"}))
    assert f"kb review verdicts {code} --by codex --apply" in out, "nothing to send again"
    assert reply.read_text().startswith(f"batch {code}\n")
    assert reply.stat().st_mode & 0o777 == 0o600
    kb_review("verdicts", code, "--by", "codex", "--apply", "--check", _check(out))
    assert status(item)[0] == "archived" and not reply.exists()

    other, _qid = note("two")
    code, _text, reply = _opened()
    elsewhere = tmp_path / "said.txt"
    elsewhere.write_text(answer(code, {other: "wrong: q says no"}))
    _apply(str(elsewhere), "opus")
    assert status(other)[0] == "archived" and elsewhere.is_file() and not reply.exists()
    assert "cannot be read" in kb_review(
        "verdicts", str(tmp_path / "none.txt"), "--by", "opus", exit_code=1
    )


def test_a_look_at_a_second_answer_leaves_the_first_in_its_place(tmp_path):
    """The dry run of a second opinion took the place of the answer that the owner was asked
    about, and the next preview by code showed the other one under the first judge's name."""
    item, _qid = note("one")
    code, _text, reply = _opened()
    first = answer(code, {item: "old: is over"})
    reply.write_text(first)
    word = _check(kb_review("verdicts", code, "--by", "sonnet"))
    second = tmp_path / "second opinion.txt"
    second.write_text(answer(code))  # it keeps the note
    args = ("verdicts", str(second), "--by", "opus")
    out = kb_review(*args)
    assert f"The first one stays: {reply}" in out
    assert f"carry it out with: kb review verdicts '{second}' --by opus --apply" in out
    assert reply.read_text() == first
    assert _check(kb_review("verdicts", code, "--by", "sonnet")) == word != _check(out)

    assert f"say --refuse {code}" in kb_review(*args, "--refuse", exit_code=1)
    second.write_text(f"batch {code}\n1 perhaps")
    assert "cannot be used" in kb_review(*args, exit_code=1)
    assert reply.read_text() == first and not reply.with_name(f"{code}.refused.txt").exists()

    second.write_text(answer(code))
    assert "Look at the preview first" in kb_review(
        *args, "--apply", "--check", word, exit_code=1
    ), "the word of the first answer does not carry out the second"
    _apply(str(second), "opus")
    assert status(item)[0] == "active" and stamps(code)[item]["by"] == "opus"
    assert second.is_file() and not list(reply.parent.glob(f"{code}*")), "the batch is finished"


def test_a_second_answer_that_was_chosen_is_the_one_after_a_cut(tmp_path, monkeypatch):
    """The first answer still lay in the folder, and the rest of the batch would have got the
    opposite verdicts from it."""
    item, _qid = note("one")
    code, _text, reply = _opened()
    reply.write_text(answer(code, {item: "old: is over"}))
    second = tmp_path / "second.txt"
    second.write_text(answer(code))  # it keeps the note
    args = ("verdicts", str(second), "--by", "opus")
    word = _check(kb_review(*args))
    with monkeypatch.context() as patch:
        patch.setattr(
            review_verdicts, "apply", lambda todo: (_ for _ in ()).throw(KeyboardInterrupt())
        )
        kb_review(*args, "--apply", "--check", word, exit_code=130)
    assert reply.read_text() == second.read_text()
    _apply(code, "opus")
    assert status(item)[0] == "active"


@pytest.mark.parametrize("on_stdin", [False, True])
def test_the_text_of_a_batch_in_the_place_of_its_answer_costs_no_answer(on_stdin):
    """The text begins with the line of the batch too, and two hundred verdicts are much work."""
    item, _qid = note("one")
    code, text, reply = _opened()
    said = answer(code, {item: "old: is over"})
    reply.write_text(said)
    source, stdin = ("-", text.read_text()) if on_stdin else (str(text), None)
    out = kb_review("verdicts", source, "--by", "sonnet", stdin=stdin, exit_code=1)
    assert f"that is the text of batch {code}" in out and str(reply) in out
    assert reply.read_text() == said and not reply.with_name(f"{code}.refused.txt").exists()
    _apply(code, "sonnet")
    assert status(item)[0] == "archived"


def test_a_refused_answer_makes_room_for_another_one():
    item, _qid = note("one")
    code, text, reply = _opened()
    missing = kb_review("verdicts", code, "--by", "sonnet", exit_code=1)
    assert f"has no answer yet, it belongs into {reply}" in missing
    for refused, why in (
        (f"batch {code}\n1 perhaps", "cannot be used"),
        ("I will not do that", 'no line "batch CODE"'),
        ("batch 000000\n1 keep", "is for batch 000000"),
    ):
        reply.write_text(refused)
        assert why in kb_review("verdicts", code, "--by", "sonnet", exit_code=1)
        assert not reply.exists() and text.is_file()
        assert reply.with_name(f"{code}.refused.txt").read_text() == refused
    reply.write_text(answer(code, {item: "noise: empty"}))
    assert "judge's name" in kb_review("verdicts", code, "--by", "a judge", exit_code=1)
    assert reply.is_file(), "the answer is not at fault"
    _apply(code, "opus")
    assert stamps(code)[item]["by"] == "opus"
    assert "there is no batch aaaaaa" in kb_review("verdicts", "aaaaaa", "--by", "x", exit_code=1)


def test_a_refused_batch_does_not_come_back_by_itself():
    """It would stand in the way of all others, each time that the owner wants to go on."""
    item, _qid = note("one")
    code, _text, reply = _opened()
    reply.write_text(f"batch {code}\n1 perhaps")
    kb_review("verdicts", code, "--by", "sonnet", exit_code=1)
    handed_out(code, hours_ago=2)
    assert kb_review("batch").startswith("nothing to judge")
    handed_out(code, hours_ago=25)
    assert set(stamps(_opened()[0])) == {item}, "its notes are in the next one"
    reply.write_text(answer(code))  # a second judge did better, and then the day was over
    assert kb_review("batch").startswith(f"batch {code}: it is judged")
    _apply(code, "opus")
    assert not list(reply.parent.glob(f"{code}*"))


def test_the_owner_can_say_no_to_what_the_dry_run_shows():
    item, _qid = note("one")
    code, text, reply = _opened()
    no = ("verdicts", code, "--by", "sonnet", "--refuse")
    assert "has no answer yet" in kb_review(*no, exit_code=1)
    reply.write_text(answer(code, {item: "noise: empty"}))
    assert "one of the two" in kb_review(*no, "--apply", exit_code=1)
    before = everything()
    assert "is set aside" in kb_review(*no)
    assert everything() == before and text.is_file() and not reply.exists()
    handed_out(code, hours_ago=2)
    assert kb_review("batch").startswith("nothing to judge"), "it is not asked about again"


def test_another_day_goes_on_with_an_answer_that_waits():
    item, _qid = note("one")
    code, text, reply = _opened()
    reply.write_text(answer(code, {item: "noise: empty"}))
    note("two")
    assert f"batch {code}" not in kb_review("batch"), "a session may be about to carry it out"
    handed_out(code, hours_ago=30)
    out = kb_review("batch")
    assert out.startswith(f"batch {code}: it is judged, but the answer was not carried out")
    assert file_in(out, "answer") == reply and "text:" not in out
    assert f"then: kb review verdicts {code} --by MODEL" in out
    _apply(code, "sonnet")
    assert not text.exists() and f"batch {code}" not in kb_review("batch")


def test_a_cut_run_is_finished_on_another_day(monkeypatch):
    from kbcore import review_verdicts

    item, qid = note("one")
    code, _text, reply = _opened()
    reply.write_text(answer(code, {item: "noise: empty"}))

    args = ("verdicts", code, "--by", "sonnet")
    word = _check(kb_review(*args))

    def power_cut(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(review_verdicts, "carry_out", power_cut)
        kb_review(*args, "--apply", "--check", word, exit_code=130)
    assert not row(qid)[0] and stamps(code)[item]["verdict"] == "noise"
    handed_out(code, hours_ago=2)
    assert "it is judged" in kb_review("batch")
    kb_review(*args, "--apply", "--check", word)
    assert status(item)[0] == "archived" and row(qid)[0]


def test_a_cut_run_that_was_taken_back_is_not_offered_again(monkeypatch):
    from kbcore import review_verdicts

    gone, _qid = note("gone")
    note("kept")
    code, _text, reply = _opened()
    reply.write_text(answer(code, {gone: "noise: empty"}))

    def power_cut(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(review_verdicts, "close_kept", power_cut)
        _apply(code, "sonnet", exit_code=130)
    kb_review("undo-auto", "--batch", code)
    handed_out(code, hours_ago=2)
    assert status(gone)[0] == "active" and reply.is_file()
    assert kb_review("batch").startswith("nothing to judge"), "its verdicts would be refused"


# --- beside the nightly pass, and switched off ---------------------------------


def test_a_batch_is_carried_out_while_the_nightly_pass_runs():
    from kbworker.consolidate import ADVISORY_KEY

    item, _qid = note("one")
    code, _text, reply = _opened()
    other, q_other = note("a local reject")
    verdict(q_other, "reject_noise")
    reply.write_text(answer(code, {item: "noise: empty"}))
    with db.advisory_lock(ADVISORY_KEY) as held:
        assert held
        _apply(code, "sonnet")
        bulk = kb_review("bulk", "--suggested-rejects", "--apply", stdin="y\n", exit_code=1)
    assert status(item)[0] == "archived" and "nothing written" in bulk
    assert status(other)[0] == "active"


def test_zero_switches_the_commands_off_but_not_the_table_and_the_undo(monkeypatch):
    item, _qid = note("one")
    code, _text, reply = _opened()
    reply.write_text(answer(code, {item: "noise: empty"}))
    _apply(code, "sonnet")
    late, _qid = note("late")
    code_late, _text, reply = _opened()
    reply.write_text(answer(code_late, {late: "noise: empty"}))
    handed_out(code_late, hours_ago=2)  # so that `kb review batch` would go on with it
    monkeypatch.setattr(settings, "kb_review_batch_max", 0)
    for argv in (["batch"], ["verdicts", code_late, "--by", "x"], ["verdicts", "-", "--by", "x"]):
        said = kb_review(*argv, stdin=answer(code_late), exit_code=1)
        assert "KB_REVIEW_BATCH_MAX=0" in said
    assert reply.is_file(), "it is good again when the switch is back"
    assert f"{code}  " in kb_review("batches")
    kb_review("undo-auto", "--batch", code)
    assert status(item)[0] == status(late)[0] == "active"


# --- every batch in one table --------------------------------------------------


def _day(code: str) -> str:
    return next(iter(stamps(code).values()))["at"][:10]


def test_the_table_says_what_the_batches_freed_and_which_were_taken_back():
    assert kb_review("batches").splitlines() == [
        "no batch yet",
        "Shown notes waiting: 0. They took 0 of the 0 places in the last 30 days.",
    ]
    notes = _five_notes()
    first, _text, reply = _opened("--n", "10")
    reply.write_text(answer(first, {**_words(notes), notes["confirmed"][0]: "noise: no"}))
    _apply(first, "sonnet")
    review.promote(notes["best"][1])  # the owner said yes

    second_item, _qid = note("second")
    shown(second_item, times=8)
    late, q_late = note("late")
    second, _text, reply = _opened("--n", "9")
    reply.write_text(answer(second, {second_item: "wrong: q says no", late: "perhaps"}, "keep"))
    # two lines of which one cannot be used: refused, so the owner leaves out the line
    reply.write_text("\n".join(r for r in reply.read_text().splitlines() if "perhaps" not in r))
    _apply(second, "haiku")
    note("third")
    third = _opened()[0]

    assert kb_review("batches").splitlines() == [
        f"{first}  {_day(first)}  sonnet read 4: kept 1, turned down 2 (noise 1, copies 1), "
        "settled elsewhere 1; 28.6% of the places freed; known answers: a person's 0 of 1 kept",
        f"{second}  {_day(second)}  haiku read 1: kept 0, turned down 1 (wrong 1), still open 1; "
        "36.4% of the places freed; known answers: none in this batch",
        f"{third}  {_day(third)}  1 notes, no answer yet",
        "together: 5 notes read, 3 turned down, 64.9% of the places freed",
        "Shown notes waiting: 0. They took 0 of the 22 places in the last 30 days (0.0%).",
        "take one back with: kb review undo-auto --batch CODE",
    ]
    assert not row(q_late)[0]
    kb_review("undo-auto", "--batch", first)
    table = kb_review("batches").splitlines()
    assert table[0] == (
        f"{first}  {_day(first)}  TAKEN BACK. sonnet read 4: kept 0, turned down 0, taken back 3, "
        "settled elsewhere 1; 0.0% of the places freed; known answers: a person's 0 of 1 kept"
    )
    assert table[3] == "together: 5 notes read, 1 turned down, 36.4% of the places freed"


def test_codex_is_not_told_what_a_batch_for_claude_would_do(monkeypatch):
    """The dry run names the notes, and what a command prints there goes to OpenAI."""
    note("open")
    note("closed", project="globex")
    code, _text, reply = _opened()
    reply.write_text(answer(code, others="noise: empty"))
    monkeypatch.setenv("CODEX_THREAD_ID", "0")
    for named, why in (("", "may see no project yet"), ("acme", "projects that Codex may not see")):
        monkeypatch.setattr(settings, "kb_review_codex_projects", named)
        for argv in ([code], [str(reply)]):
            out = kb_review("verdicts", *argv, "--by", "codex", exit_code=1)
            assert why in out and "globex" not in out
    assert reply.is_file()
    monkeypatch.delenv("CODEX_THREAD_ID")
    assert 'globex "note closed"' in kb_review("verdicts", code, "--by", "sonnet")


def test_what_is_left_counts_only_what_the_reader_may_see(monkeypatch):
    monkeypatch.setattr(settings, "kb_review_codex_projects", "acme")
    note("one")
    shown(note("closed", project="globex")[0], times=3)
    code, _text, reply = _opened("--for", "codex")
    shown(note("unseen lately")[0], days_ago=31)
    two, _qid = note("two")
    review.queue_review(two, "unverified_extraction")
    shown(two, times=2)
    reply.write_text(answer(code))
    assert "Shown notes waiting: 1. They took 2 of the 5 places in the last 30 days (40.0%)." in (
        _apply(code, "codex")
    )
    assert "Shown notes waiting: 2. They took 5 of the 5 places in the last 30 days (100.0%)." in (
        kb_review("batches")
    )


# --- worth a yes ---------------------------------------------------------------


def test_the_list_of_notes_that_are_worth_a_yes():
    note("plain")
    before = {show: kb_review("list", "--show", show) for show in ("waiting", "all")}
    assert "confirm" not in review_list.page("all").open
    assert review_list.page("confirm").open["confirm"] == 0

    best, q_best = note("best")
    code, _text, reply = _opened()
    reply.write_text(f"batch {code}\n{stamps(code)[best]['n']} confirm: nothing else says it")
    _apply(code, "sonnet")
    found = review_list.page("confirm")
    assert [e.queue_id for e in found.entries] == [q_best] and found.open["confirm"] == 1
    out = kb_review("list", "--show", "confirm")
    assert f"worth a yes, says sonnet: nothing else says it (kb review promote {q_best})" in out
    assert "note best" in out and "note plain" not in out
    # Such a row is one of the machine notes: the sum does not count it twice.
    counted = review_list.page("all").open
    assert counted["all"] == counted["unverified_extraction"] == 2

    review.promote(q_best)
    assert review_list.page("confirm").entries == []
    after = {show: kb_review("list", "--show", show) for show in ("waiting", "all")}
    assert after == before, "a list without such rows prints as it did"


def test_a_row_without_the_mark_prints_as_before():
    _item, qid = note("plain")
    verdict(qid, "keep")
    out = kb_review("list", "--show", "all")
    assert "worth a yes" not in out and "keep" in out


def test_the_report_asks_who_is_asking():
    from kbcore import scope
    from kbcore.errors import InvalidOperation

    with scope.use_principal(scope.Principal(name="guest", is_owner=False)):
        with pytest.raises(InvalidOperation, match="owner only"):
            review_batch_report.table()
    assert review_batch.unfinished("claude") == {}
