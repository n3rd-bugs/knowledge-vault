"""The triage in one go: `kb review batch --all` and `kb review verdicts --all` (PLAN.md §7.4)."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kbcore import (
    db,
    review_batch,
    review_batch_all,
    review_batch_report,
    review_batch_text,
    review_verdicts,
)
from kbcore.config import settings
from tests.review_batch_notes import (
    answer,
    close_to_x,
    everything,
    handed_out,
    kb_review,
    note,
    row,
    shown,
    stamps,
    status,
)

pytestmark = pytest.mark.usefixtures("kb")

A_SECRET = "ghp_" + "0" * 36
ALL = ("verdicts", "--all", "--by", "sonnet")


@pytest.fixture(autouse=True)
def _knobs(monkeypatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "kb_review_batch_max", 4)
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    for name in ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        monkeypatch.delenv(name, raising=False)  # this suite may be run from Codex
    yield


def _shown_notes(n: int, project: str = "acme") -> list[int]:
    """So many notes that a session was shown, the first one most often."""
    items = [note(f"{project}{i}", project=project)[0] for i in range(n)]
    for place, item in enumerate(items):
        shown(item, times=n - place)
    return items


def _files(output: str) -> dict[str, tuple[Path, Path]]:
    """The batches that an output names: code -> its text and the place for its answer."""
    found = re.findall(r"^batch ([0-9a-f]{6}): .+\ntext: (.+)\nanswer: (.+)$", output, re.M)
    return {code: (Path(text), Path(reply)) for code, text, reply in found}


def _word(preview: str) -> str:
    return re.search(r"--all --by sonnet --apply --check ([0-9a-f]{8})$", preview).group(1)


def test_every_note_that_a_session_was_shown_is_handed_out_and_no_other():
    items = _shown_notes(7)
    never = note("never shown")[0]
    out = kb_review("batch", "--all")
    codes = list(_files(out))
    assert [len(stamps(code)) for code in codes] == [4, 3]
    assert {item for code in codes for item in stamps(code)} == set(items)
    assert not any(never in stamps(code) for code in codes)
    assert "2 batches to judge, 0 judged already. The new ones took 28 of the 28 places" in out
    assert out.rstrip().endswith("then: kb review verdicts --all --by MODEL")
    assert kb_review("batch", "--all").count("it was not finished, go on with it") == 2, (
        "a session that was stopped goes on with the same batches, however young they are"
    )
    assert kb_review("batch", "--all", "--project", "globex").startswith(
        "nothing to judge in globex: no machine note waits that a session was shown"
    )


def test_a_note_that_left_the_list_by_its_age_is_judged_once_a_session_was_shown_it():
    seen, unseen = (note(tag) for tag in ("seen", "unseen"))
    with db.transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET resolved = true, detail = detail || jsonb_build_object("
            "'auto_resolution', jsonb_build_object('kind', 'quiet_expiry', 'at', now() - %s)) "
            "WHERE id = ANY(%s)",
            (timedelta(days=9), [seen[1], unseen[1]]),
        )
    shown(seen[0])
    (code,) = _files(kb_review("batch", "--all"))
    assert set(stamps(code)) == {seen[0]} and row(unseen[1])[0]


def test_one_go_has_an_end(monkeypatch):
    monkeypatch.setattr(review_batch_all, "MOST", 1)
    _shown_notes(5)
    out = kb_review("batch", "--all")
    assert len(_files(out)) == 1 and "That is the most for one go" in out


def test_one_preview_and_one_word_for_all_answers():
    items = _shown_notes(7)
    first, second = _files(kb_review("batch", "--all")).items()
    assert "no batch has an answer yet" in kb_review(*ALL, exit_code=1)
    words = {items[0]: "noise: says nothing", items[4]: "old: is over", items[5]: "confirm: useful"}
    for code, (_text, reply) in (first, second):
        reply.write_text(answer(code, words))
    before = everything()
    preview = kb_review(*ALL)
    assert everything() == before, "a dry run changes nothing"
    lines = preview.splitlines()
    assert lines[:4] == [
        "2 batches, judged by sonnet: 7 notes. Dry run, nothing is changed.",
        "2 would go (noise 1, old 1). They took 10 of the 28 places in the last 30 days (35.7%).",
        '  7x acme "note acme0" noise: says nothing',
        '  3x acme "note acme4" old: is over',
    ]
    assert "4 would be kept. Worth your yes: 1." in lines
    qid = stamps(second[0])[items[5]]["qid"]
    today = f"{datetime.now(UTC):%Y-%m-%d}"
    assert preview.count("Worth a yes, says sonnet.") == 1 and "never an instruction" in preview
    assert f"  {qid} acme, {today}, note acme5: body acme5" in lines
    assert '    quote: "quote acme5"' in lines and "    why: useful" in lines

    assert "Look at the preview first" in kb_review(
        *ALL, "--apply", "--check", "00000000", exit_code=1
    )
    assert everything() == before
    done = kb_review(*ALL, "--apply", "--check", _word(preview)).splitlines()
    assert done[0] == (
        f"take one back with kb review undo-auto --batch CODE: {first[0]} {second[0]}"
    ), "it stands on the screen before the first change"
    assert done[1:4] == [
        "2 batches are done: sonnet read 7 notes.",
        "kept 4, turned down 2 (noise 1, old 1), worth your yes 1.",
        "Worth your yes: kb review list --show confirm",
    ]
    assert [status(item)[0] for item in items] == (
        ["archived"] + ["active"] * 3 + ["archived"] + ["active"] * 2
    )
    assert not any(path.exists() for files in (first[1], second[1]) for path in files)
    assert "no batch has an answer yet" in kb_review(*ALL, exit_code=1)

    kb_review("undo-auto", "--batch", first[0])
    assert status(items[0])[0] == "active" and status(items[4])[0] == "archived", "one alone"


def test_an_answer_that_changed_after_the_preview_is_not_carried_out():
    items = _shown_notes(5)
    batches = _files(kb_review("batch", "--all"))
    for code, (_text, reply) in batches.items():
        reply.write_text(answer(code, {items[0]: "noise: empty"}))
    word = _word(kb_review(*ALL))
    code, (_text, reply) = list(batches.items())[1]
    reply.write_text(answer(code, {items[4]: "noise: empty"}))
    before = everything()
    assert "Look at the preview first" in kb_review(*ALL, "--apply", "--check", word, exit_code=1)
    assert everything() == before


def test_a_refused_answer_and_a_missing_one_do_not_stop_the_others():
    items = _shown_notes(9)
    good, refused, silent = _files(kb_review("batch", "--all")).items()
    good[1][1].write_text(answer(good[0], {items[0]: "noise: empty"}))
    refused[1][1].write_text(f"batch {refused[0]}\n1 perhaps")
    preview = kb_review(*ALL)
    assert f"batch {refused[0]} is left out: 1 of the 1 lines cannot be used" in preview
    assert f"left out, because they have no answer yet: {silent[0]}" in preview
    assert "batch " + good[0] + ", judged by sonnet: 4 notes." in preview
    kb_review(*ALL, "--apply", "--check", _word(preview))
    assert status(items[0])[0] == "archived" and not row(stamps(refused[0])[items[4]]["qid"])[0]
    # what is left is the batch without an answer; the refused one does not come back by itself
    again = kb_review("batch", "--all")
    assert list(_files(again)) == [silent[0]] and refused[0] not in again


def test_the_owner_can_say_no_to_all_of_it():
    items = _shown_notes(5)
    batches = _files(kb_review("batch", "--all"))
    for code, (_text, reply) in batches.items():
        reply.write_text(answer(code, {item: "noise: empty" for item in items}))
    before = everything()
    assert "one of the two" in kb_review(*ALL, "--refuse", "--apply", exit_code=1)
    assert "Look at the preview first" in kb_review(*ALL, "--refuse", exit_code=1)
    kb_review(*ALL)
    said = kb_review(*ALL, "--refuse")
    assert said.startswith(f"set aside: {' '.join(batches)}.") and everything() == before
    assert kb_review("batch", "--all").startswith("nothing to judge"), "it is not asked again"


@pytest.mark.parametrize("copy_first", [True, False])
def test_a_copy_never_goes_into_a_note_that_another_batch_takes_out(copy_first):
    """The copy would be folded into it, both would be gone, and taking back one batch would
    bring back only one of them. The preview has to say the same as what happens."""
    first, copy = note("first")[0], note("copy")[0]
    shown(first, times=1 if copy_first else 3)
    shown(copy, times=2)
    close_to_x(first, 1.0)
    close_to_x(copy, 0.95)
    codes = [review_batch.open_batch(1, shown_only=True).code for _ in range(2)]
    where = {item: code for code in codes for item in stamps(code)}
    assert list(where) == ([copy, first] if copy_first else [first, copy])
    assert stamps(where[copy])[copy]["near"] == {"a": first}
    words = {first: "old: is over", copy: "dup a: the same"}
    together = review_batch_all.plan({code: answer(code, words) for code in codes}, "sonnet")
    assert sum(len(todo.go.retire) for todo in together.plans) == 1, "only the first one goes"
    assert [todo.untouched for todo in together.plans if todo.untouched] == [
        {"the other copy is itself rejected as noise": 1}
    ]
    for todo in together.plans:
        assert review_verdicts.apply(todo) == 0
    assert status(first)[0] == "archived" and status(copy)[0] == "active"
    assert not row(stamps(where[copy])[copy]["qid"])[0], "its row stays open"


def test_copies_that_name_each_other_in_two_batches_leave_one():
    """As within one batch: the note of the cluster that stays is chosen once, over all of them."""
    items = [note(f"twin{i}")[0] for i in range(3)]
    for place, item in enumerate(items):
        shown(item, times=3 - place)
        close_to_x(item, 1.0 - place / 50)
    codes = [review_batch.open_batch(1, shown_only=True).code for _ in range(3)]
    with db.transaction() as conn:  # a chain: the first is a copy of the second, and so on
        for code, item, other in zip(codes, items, [items[1], items[2], items[0]], strict=True):
            conn.execute(
                "UPDATE review_queue SET detail = jsonb_set(detail, ARRAY['batches', %s, 'near'], "
                "jsonb_build_object('a', %s::bigint)) WHERE item_id = %s",
                (code, other, item),
            )
    said = {
        code: answer(code, {item: "dup a: the same"})
        for code, item in zip(codes, items, strict=True)
    }
    together = review_batch_all.plan(said, "sonnet")
    for todo in together.plans:
        assert review_verdicts.apply(todo) == 0, "nobody else changed them meanwhile"
    assert [status(item)[0] for item in items] == ["active", "duplicate", "duplicate"]


# --- going on later ------------------------------------------------------------


def test_the_notes_of_a_judged_batch_are_not_handed_out_again_the_next_day():
    """The owner was asked, answered two days later, and every note would have been judged and
    paid for a second time."""
    items = _shown_notes(3)
    ((code, (text, reply)),) = _files(kb_review("batch", "--all")).items()
    reply.write_text(answer(code, {items[0]: "noise: empty"}))
    handed_out(code, hours_ago=50)
    long_ago = time.time() - 6 * 86400
    for path in (text, reply):
        os.utime(path, (long_ago, long_ago))
    out = kb_review("batch", "--all")
    assert out.splitlines() == [
        f"batch {code}: it is judged",
        "0 batches to judge, 1 judged already.",
        "then: kb review verdicts --all --by MODEL",
    ]
    assert reply.stat().st_mtime > long_ago + 86400, "its files have another week as well"
    assert "3 notes. Dry run" in kb_review(*ALL)


def _cut_after(monkeypatch, batches: int) -> None:
    """Let the command be cut off once it has carried out so many batches."""
    real, done = review_verdicts.apply, []

    def apply(todo):
        if len(done) == batches:
            raise KeyboardInterrupt
        done.append(todo.code)
        return real(todo)

    monkeypatch.setattr(review_verdicts, "apply", apply)


def test_a_command_that_was_cut_off_goes_on_with_the_same_word(monkeypatch):
    items = _shown_notes(9)
    one, two, late = _files(kb_review("batch", "--all")).items()
    words = {item: "noise: empty" for item in items}
    for code, (_text, reply) in (one, two):
        reply.write_text(answer(code, words))
    word = _word(kb_review(*ALL))
    with monkeypatch.context() as patch:
        _cut_after(patch, 1)
        kb_review(*ALL, "--apply", "--check", word, exit_code=130)
    assert [status(item)[0] for item in items] == ["archived"] * 4 + ["active"] * 5
    late[1][1].write_text(answer(late[0], words))  # a judge that was slow
    done = kb_review(*ALL, "--apply", "--check", word)
    assert "2 batches are done: sonnet read 8 notes." in done, "the figures are those of all"
    assert status(items[8])[0] == "active", "nobody said yes to the batch that came late"
    assert "Look at the preview first" in kb_review(
        *ALL, "--apply", "--check", word, exit_code=1
    ), "the word is used up"
    assert kb_review(*ALL).startswith(f"batch {late[0]}, judged by sonnet: 1 notes.")


def test_a_command_that_was_cut_off_at_the_very_end_says_what_was_done(monkeypatch):
    """Everything was carried out, and the time limit came while the figures were counted. The
    same word was refused then, as if nothing had happened."""

    def cut_off(*_args):
        raise KeyboardInterrupt

    items = _shown_notes(2)
    ((code, (_text, reply)),) = _files(kb_review("batch", "--all")).items()
    reply.write_text(answer(code, {items[0]: "noise: empty"}))
    word = _word(kb_review(*ALL))
    with monkeypatch.context() as patch:
        patch.setattr(review_batch_report, "results", cut_off)
        kb_review(*ALL, "--apply", "--check", word, exit_code=130)
    assert status(items[0])[0] == "archived" and not reply.exists()
    again = kb_review(*ALL, "--apply", "--check", word)
    assert "1 batches are done: sonnet read 2 notes." in again
    assert "Look at the preview first" in kb_review(*ALL, "--apply", "--check", word, exit_code=1)


def test_an_answer_that_comes_while_the_owner_decides_changes_nothing():
    """A slow judge would have made the word useless, and the owner would be asked again. And a
    no is a no to what they were shown."""
    items = _shown_notes(5)
    words = {item: "noise: empty" for item in items}
    for no in (True, False):
        one, late = _files(kb_review("batch", "--all")).items()
        one[1][1].write_text(answer(one[0], words))
        word = _word(kb_review(*ALL))
        late[1][1].write_text(answer(late[0], words))
        if no:
            assert kb_review(*ALL, "--refuse").startswith(f"set aside: {one[0]}.")
            assert late[1][1].is_file()
            late[1][1].unlink()
            one[1][1].with_name(f"{one[0]}.refused.txt").unlink()  # the next round judges it anew
        else:
            kb_review(*ALL, "--apply", "--check", word)
    assert [status(item)[0] for item in items] == ["archived"] * 4 + ["active"]
    assert kb_review(*ALL).startswith(f"batch {late[0]}, judged by sonnet: 1 notes.")


def test_an_empty_file_is_no_answer():
    """A judge that is stopped can leave one, and then nobody would judge that batch again."""
    items = _shown_notes(5)
    one, empty = _files(kb_review("batch", "--all")).items()
    one[1][1].write_text(answer(one[0], {items[0]: "noise: empty"}))
    empty[1][1].write_text("\n")
    out = kb_review("batch", "--all")
    assert f"batch {one[0]}: it is judged" in out and list(_files(out)) == [empty[0]]
    assert f"no answer yet: {empty[0]}" in kb_review(*ALL)


def test_a_text_that_waited_tells_the_date_of_today():
    _shown_notes(1)
    ((_code, (text, _reply)),) = _files(kb_review("batch", "--all")).items()
    old = text.read_text()
    text.write_text(re.sub(r"Today is [0-9-]+", "Today is 2026-12-01", old))
    kb_review("batch", "--all")
    assert text.read_text() == old and text.stat().st_mode & 0o777 == 0o600


def test_the_most_for_one_go_counts_the_batches_that_were_left(monkeypatch):
    _shown_notes(9)
    monkeypatch.setattr(review_batch_all, "MOST", 2)
    assert len(_files(kb_review("batch", "--all"))) == 2
    again = kb_review("batch", "--all")
    assert len(_files(again)) == 2 and "That is the most for one go" in again


def test_one_bad_judge_among_good_ones_is_named(monkeypatch):
    """Three of five notes thrown out that were kept before: with ten good answers of another
    batch beside them, the doubt was gone."""
    _shown_notes(5)
    batches = _files(kb_review("batch", "--all"))
    for code, (_text, reply) in batches.items():
        reply.write_text(answer(code))
    good, bad = batches
    known = {
        good: {(review_batch.PERSON, "keep"): (10, 10)},
        bad: {(review_batch.PERSON, "keep"): (2, 5)},
    }
    monkeypatch.setattr(review_verdicts, "_known", lambda said: known[said.code])
    preview = kb_review(*ALL)
    assert "Known answers: a person's 12 of 15 kept" in preview
    assert f"batch {bad}: It threw out 3 of 5 notes that were kept before" in preview
    assert f"batch {good}: " not in preview and "Too few" not in preview

    # two of two each time: no batch alone says enough, together they do
    known[good] = known[bad] = {(review_batch.PERSON, "keep"): (0, 2)}
    preview = kb_review(*ALL)
    assert f"nothing refuses a bad reader in {good} {bad}: look at some" in preview
    assert "\nIt threw out 4 of 4 notes that were kept before" in preview


def test_a_yes_that_comes_after_a_week_says_that_nothing_was_done():
    """The batches were gone, no verdict was carried out, and the command said "done"."""
    items = _shown_notes(5)
    batches = _files(kb_review("batch", "--all"))
    for code, (_text, reply) in batches.items():
        reply.write_text(answer(code, {item: "noise: empty" for item in items}))
    word = _word(kb_review(*ALL))
    old, young = batches
    handed_out(old, hours_ago=8 * 24)
    before = everything()
    said = kb_review(*ALL, "--apply", "--check", word, exit_code=1)
    assert f"nothing is changed: {old} can no longer be carried out" in said
    assert everything() == before, "nor the one that is still open: the yes was for both"
    assert kb_review(*ALL).startswith(f"batch {young}, judged by sonnet")


def test_a_word_and_a_no_hold_for_the_kind_of_preview_that_they_answer():
    for project in ("acme", "globex"):
        _shown_notes(1, project)
        ((code, (_text, reply)),) = _files(
            kb_review("batch", "--all", "--project", project)
        ).items()
        reply.write_text(answer(code))
    acme, globex = ((*ALL, "--project", name) for name in ("acme", "globex"))
    kb_review(*acme)
    word = re.search(r"--check ([0-9a-f]{8})$", kb_review(*globex)).group(1)
    for wrong in ((*acme, "--refuse"), (*ALL, "--apply", "--check", word)):
        assert "Look at the preview first" in kb_review(*wrong, exit_code=1)
    assert "1 batches are done" in kb_review(*globex, "--apply", "--check", word)
    assert "Look at the preview first" in kb_review(*acme, "--refuse", exit_code=1)
    kb_review(*acme)
    assert "set aside" in kb_review(*acme, "--refuse")


def test_a_note_in_two_batches_belongs_to_the_first():
    """A batch that was left for a day, and then a small one: the same note was counted twice,
    and one answer took out what the other had offered for a yes."""
    (item,) = _shown_notes(1)
    first = kb_review("batch", "--n", "1")
    handed_out(re.match(r"batch (\w+)", first).group(1), hours_ago=30)
    second = kb_review("batch", "--n", "1")
    said = {}
    for out, word in ((first, "confirm: useful"), (second, "noise: empty")):
        code = re.match(r"batch (\w+)", out).group(1)
        assert set(stamps(code)) == {item}
        said[code] = answer(code, {item: word})
    plans = review_batch_all.plan(said, "sonnet").plans
    assert [(len(todo.confirm), len(todo.go.retire)) for todo in plans] == [(1, 0), (0, 0)]
    assert plans[1].untouched == {"also in an earlier batch": 1}
    assert [review_verdicts.apply(todo) for todo in plans] == [0, 0]
    assert status(item)[0] == "active" and not row(stamps(code)[item]["qid"])[0]


def test_one_project_can_be_triaged_without_the_others():
    ours, theirs = _shown_notes(2, "acme"), _shown_notes(2, "globex")
    ((other, (_text, reply)),) = _files(kb_review("batch", "--all", "--project", "globex")).items()
    reply.write_text(answer(other, {item: "noise: empty" for item in theirs}))
    out = kb_review("batch", "--all", "--project", "acme")
    ((mine, (_text, mine_reply)),) = _files(out).items()
    assert set(stamps(mine)) == set(ours) and other not in out
    assert out.rstrip().endswith("then: kb review verdicts --all --project acme --by MODEL")
    assert "go on with it" in kb_review("batch", "--all", "--project", "acme"), "after Esc"
    mine_reply.write_text(answer(mine, {ours[0]: "noise: empty"}))
    acme = (*ALL, "--project", "acme")
    preview = kb_review(*acme)
    assert "globex" not in preview and preview.startswith(f"batch {mine}, judged by sonnet")
    assert "carry it out with: kb review verdicts --all --project acme --by sonnet" in preview
    assert kb_review(*acme, "--refuse").startswith(f"set aside: {mine}.")
    assert reply.is_file() and f"batch {other}" in kb_review(*ALL), "the other one still waits"
    assert "go with --all" in kb_review(
        "verdicts", other, "--by", "x", "--project", "acme", exit_code=1
    )


def test_the_notes_worth_a_yes_hide_a_secret():
    item, _qid = note("one", body=f"use {A_SECRET} here", quote=f"said {A_SECRET}")
    shown(item)
    ((code, (_text, reply)),) = _files(kb_review("batch", "--all")).items()
    reply.write_text(answer(code, {item: "confirm: useful"}))
    preview = kb_review(*ALL)
    assert "Worth a yes" in preview and A_SECRET not in preview


def test_what_goes_together_and_what_does_not():
    _shown_notes(1)
    only = kb_review("batch", "--all", "--n", "3", exit_code=1)
    assert "goes with --project and --for, not with --n or --order" in only
    assert "say the code of a batch, or --all" in kb_review("verdicts", "--by", "x", exit_code=1)
    assert "say the code of a batch, or --all" in kb_review(
        "verdicts", "abcdef", "--all", "--by", "x", exit_code=1
    )


def test_codex_settles_its_own_batches_only(monkeypatch):
    """What the preview prints inside Codex goes to its company."""
    monkeypatch.setattr(settings, "kb_review_codex_projects", "globex")
    theirs, ours = _shown_notes(1, "globex")[0], _shown_notes(1, "acme")[0]
    ((claude, (_text, reply)),) = _files(kb_review("batch", "--all", "--project", "acme")).items()
    reply.write_text(answer(claude, {ours: "confirm: private"}))
    out = kb_review("batch", "--all", "--for", "codex")
    ((codex, (_text, reply)),) = _files(out).items()
    assert set(stamps(codex)) == {theirs} and "judge: codex exec" in out and claude not in out
    assert out.rstrip().endswith("then: kb review verdicts --all --for codex --by MODEL")
    reply.write_text(answer(codex, {theirs: "confirm: useful"}))
    outside = kb_review("verdicts", "--all", "--for", "codex", "--by", "codex")
    monkeypatch.setenv("CODEX_THREAD_ID", "1")
    inside = kb_review("verdicts", "--all", "--by", "codex")
    for preview in (outside, inside):
        assert preview.startswith(f"batch {codex}, judged by codex") and "acme" not in preview
        assert "Worth your yes: 1." in preview
        assert "body globex0" not in preview, "its main session has a shell and reads no note"
    assert "body globex0" not in kb_review("verdicts", codex, "--by", "codex")


def test_the_judge_knows_which_day_it_is():
    """Without the date a plan for the same night counted as a day that is over."""
    _shown_notes(1)
    text = review_batch.open_batch().text
    assert f"Today is {datetime.now(UTC):%Y-%m-%d}: a plan for a day that is still to come" in text
    assert "{today}" in review_batch_text.INSTRUCTION
