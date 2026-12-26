"""Which machine notes were of use on one day only (kbcore.lasting): the marks, the learning and
what is done with it. Real DB in kb_test. The vectors are planted: noise, and on the first axis
how much a note is of the lasting kind."""

from __future__ import annotations

import json
import math
import os
import struct
import time
from collections.abc import Collection

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # on a busy machine many threads take minutes
import numpy as np
import psycopg
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import (
    db,
    lasting,
    lasting_fit,
    recall,
    review,
    review_apply,
    review_auto,
    review_batch,
    search,
)
from kbcore.config import Settings, settings
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest
from tests.review_batch_notes import (
    answer,
    carried_out,
    close_to_x,
    everything,
    handed_out,
    note,
    shown,
    status,
)
from tests.test_session_mail import _token, as_

pytestmark = pytest.mark.usefixtures("kb")

DIM = settings.kb_embed_dim


@pytest.fixture(autouse=True)
def _batches(monkeypatch):
    monkeypatch.setattr(settings, "kb_review_batch_max", 200)


def _plant(
    vectors: list[list[float] | None],
    *,
    trust: str = "unverified",
    status: str = "active",
    days: float = 10,
    model: str | None = None,
    ord_: int = 0,
    **meta: str | None,
) -> list[int]:
    """A note for each of the vectors."""
    ids = []
    with db.transaction() as conn:
        first = conn.execute("SELECT count(*) FROM items").fetchone()[0]
        for n, vector in enumerate(vectors, first):
            row = conn.execute(
                """
                WITH s AS (
                  INSERT INTO sources (kind, uri, project, content_hash, trust)
                  VALUES ('session', %(name)s, 'acme', %(name)s, %(trust)s) RETURNING id
                ), i AS (
                  INSERT INTO items
                    (source_id, project, type, title, body, status, meta, created_at)
                  SELECT id, 'acme', 'note', %(name)s, %(name)s, %(status)s, %(meta)s,
                         now() - make_interval(secs => %(age)s) FROM s RETURNING id
                )
                INSERT INTO chunks (item_id, ord, text, text_hash, embedding, embed_model)
                SELECT id, %(ord)s, %(name)s, %(name)s, %(vector)s::vector, %(model)s FROM i
                RETURNING item_id
                """,
                {
                    "name": f"planted {n}",
                    "trust": trust,
                    "status": status,
                    "meta": json.dumps(meta),
                    "age": days * 86400,
                    "ord": ord_,
                    "vector": vector and json.dumps(vector),
                    "model": model or settings.kb_embed_model,
                },
            ).fetchone()
            ids.append(row[0])
    return ids


def _marked(n: int, apart: float = 3.0) -> dict[int, bool]:
    """``n`` lasting notes and as many others, and what they are."""
    vectors = np.random.default_rng(3).normal(size=(2 * n, DIM))
    vectors[:n, 0] += apart
    vectors[n:, 0] -= apart
    ids = _plant(vectors.tolist())
    return dict.fromkeys(ids[:n], True) | dict.fromkeys(ids[n:], False)


def _rows() -> int:
    with db.connect() as conn:
        return conn.execute("SELECT count(*) FROM lasting_models").fetchone()[0]


# --- the marks -----------------------------------------------------------------


def test_marks_are_read_line_by_line():
    text = (
        '{"id": 7, "lasting": true}\n\n  {"lasting": false, "id": 8}  \n{"id": 7, "lasting": true}'
    )
    assert lasting.read_marks(text) == {7: True, 8: False}
    assert lasting.read_marks("\n") == {}


@pytest.mark.parametrize(
    "line",
    [
        "7 true",
        "null",
        "[7, true]",
        '{"id": 7}',
        '{"id": 7, "lasting": true, "why": "x"}',
        '{"id": "7", "lasting": true}',
        '{"id": 7.0, "lasting": true}',
        '{"id": true, "lasting": true}',
        '{"id": null, "lasting": true}',
        '{"id": 0, "lasting": true}',
        '{"id": 9223372036854775808, "lasting": true}',
        '{"id": 7, "lasting": 1}',
        '{"id": 7, "lasting": "true"}',
        '{"id": 7, "lasting": null}',
        '{"id": 7, "lasting": true} {"id": 8, "lasting": true}',
        "[" * 100_000,
    ],
)
def test_a_line_of_another_form_is_named(line):
    with pytest.raises(InvalidOperation, match="^line 3 is not of the form") as refused:
        lasting.read_marks(f'{{"id": 1, "lasting": true}}\n\n{line}')
    assert len(str(refused.value)) < 100


def test_a_note_with_two_different_marks_is_named():
    with pytest.raises(InvalidOperation, match="line 2: note 7 has two different marks"):
        lasting.read_marks('{"id": 7, "lasting": true}\n{"id": 7, "lasting": false}')


def _judged(words: dict[int, str]) -> str:
    """A batch of the open notes with these words for an answer; its code."""
    code = review_batch.open_batch().code
    assert carried_out(answer(code, words)) == 0
    return code


def test_the_words_of_a_review_batch_are_marks():
    known, q_known = note("a person has confirmed it")
    review.promote(q_known)
    names = ("keep", "confirm", "noise", "old", "wrong", "dup")
    notes = {name: note(name)[0] for name in names}
    close_to_x(notes["keep"], 0.0)
    close_to_x(notes["dup"], 0.0)
    assert lasting.verdicts() == {}
    review_batch.open_batch()  # nobody has answered this one
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET detail = detail - 'batches'")

    words = {notes[word]: f"{word}: the reason" for word in ("confirm", "noise", "old", "wrong")}
    code = _judged({**words, notes["dup"]: "dup a: the same", known: "old: it was so in May"})
    said = {"keep": True, "confirm": True, "noise": False, "old": False}
    expected = {notes[name]: lasts for name, lasts in said.items()} | {known: False}
    assert lasting.verdicts() == expected, "wrong and dup say nothing about it"
    review_apply.undo_auto_applied(batch="ffffff")
    assert lasting.verdicts() == expected
    review_apply.undo_auto_applied(batch=code)
    assert lasting.verdicts() == {}


def test_a_batch_that_closed_no_row_can_be_taken_back_too():
    item, _qid = note("worth a yes")
    code = _judged({item: "confirm: useful"})
    assert lasting.verdicts() == {item: True}
    review_apply.undo_auto_applied(batch=code)
    assert lasting.verdicts() == {}


def test_what_was_taken_back_does_not_count_again_after_the_next_decision():
    """Another batch, the owner and the night each write over the mark that it was taken back."""
    known, q_known = note("a person has confirmed it")
    review.promote(q_known)
    (again, _), (dismissed, q_dismissed), (replaced, _) = map(note, ("again", "closed", "replaced"))
    code = _judged({known: "old: over", again: "old: over"})
    said = {known: False, again: False, dismissed: True, replaced: True}
    assert lasting.verdicts() == said
    review_apply.undo_auto_applied(batch=code)
    handed_out(code, hours_ago=25)  # until then it keeps its rows
    review.dismiss(q_dismissed)
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'superseded' WHERE id = %s", (replaced,))
    assert review_auto.close_moot_rows() == 1
    _judged({again: "wrong: it never was"})
    assert lasting.verdicts() == {known: True}, "the word of the second batch"


def test_what_was_taken_back_stays_out_when_the_owner_decides_by_hand():
    """A yes and a no by hand close the row, and leave there what the batch wrote about it."""
    (confirmed, q_confirmed), (refused, q_refused) = note("confirmed"), note("refused")
    code = _judged({refused: "old: over"})
    assert lasting.verdicts() == {confirmed: True, refused: False}
    review_apply.undo_auto_applied(batch=code)
    review.promote(q_confirmed)
    review.reject(q_refused)
    assert lasting.verdicts() == {}


def test_the_owners_answer_to_a_note_worth_a_yes_changes_no_word():
    (confirmed, q_confirmed), (refused, q_refused) = note("confirmed"), note("refused")
    _judged({confirmed: "confirm: useful", refused: "confirm: useful"})
    review.promote(q_confirmed)
    review.reject(q_refused)
    assert lasting.verdicts() == {confirmed: True, refused: True}


def test_a_row_that_waits_for_a_yes_speaks_for_the_batch_that_asks_for_it():
    """An older batch is finished after that one, and then taken back."""
    item, _qid = note("judged twice")
    older = review_batch.open_batch().code
    handed_out(older, hours_ago=25)  # until then it keeps its rows
    _judged({item: "confirm: useful"})
    review_batch.hand_out_again(older)
    assert carried_out(answer(older, {item: "old: over"})) == 0
    assert lasting.verdicts() == {item: False}
    review_apply.undo_auto_applied(batch=older)
    assert lasting.verdicts() == {item: True}


def test_a_row_that_a_cut_left_half_done_does_not_count(monkeypatch):
    """It carries the code of the batch, but it is open and its note is as before: taking the
    batch back leaves it alone."""
    known, q_known = note("a person has confirmed it")
    review.promote(q_known)
    item, _qid = note("half done")
    code = review_batch.open_batch().code
    text = answer(code, {known: "old: over", item: "old: over"})

    def cut(_qid):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(review, "reject", cut)
        with pytest.raises(KeyboardInterrupt):
            carried_out(text)
    assert review_apply.undo_auto_applied(batch=code) == []
    assert lasting.verdicts() == {}
    assert carried_out(text) == 0
    assert lasting.verdicts() == {known: False, item: False}


def test_after_a_cut_the_rows_that_are_done_count(monkeypatch):
    items = [note(name)[0] for name in ("first", "second")]
    code = review_batch.open_batch().code
    text = answer(code, dict.fromkeys(items, "old: over"))
    reject, asked = review.reject, []

    def cut(qid):
        asked.append(qid)
        if len(asked) == 2:
            raise KeyboardInterrupt
        return reject(qid)

    with monkeypatch.context() as patched:
        patched.setattr(review, "reject", cut)
        with pytest.raises(KeyboardInterrupt):
            carried_out(text)
    (done,) = [item for item in items if status(item)[0] != "active"]
    assert lasting.verdicts() == {done: False}
    assert carried_out(text) == 0
    assert lasting.verdicts() == dict.fromkeys(items, False)


def test_the_latest_word_on_a_note_counts(monkeypatch):
    # The words lie in the row in the order of the codes: here the oldest first.
    codes = iter(("aaaaaa", "bbbbbb", "cccccc"))
    monkeypatch.setattr(review_batch.secrets, "token_hex", lambda _n: next(codes))
    first, _qid = note("first")
    _judged({})
    assert lasting.verdicts() == {first: True}
    # From now on it comes with other notes, as one whose answer is known.
    second, _qid = note("second")
    _judged({first: "old: over by now", second: "wrong: it never was"})
    assert lasting.verdicts() == {first: False}
    third, _qid = note("third")
    latest = _judged({first: "confirm: still so", third: "noise: empty"})
    assert lasting.verdicts() == {first: True, third: False}
    review_apply.undo_auto_applied(batch=latest)
    assert lasting.verdicts() == {first: False}


# --- learning ------------------------------------------------------------------


@pytest.mark.parametrize("words", [0, 12])
@pytest.mark.parametrize(("notes", "width"), [(30, 50), (50, 30)])
def test_both_ways_of_solving_give_the_same_line(notes, width, words):
    """A centre is a column of ones that costs nothing. The marks have one, and the words of
    review batches, which lie elsewhere and say something else more often, have their own."""
    n = np.arange(notes)
    marked, kinds = n >= words, np.where(n >= words, n % 3 == 0, n % 4 > 0)
    rows = np.random.default_rng(7).normal(size=(notes, width)) + 5 * marked[:, None]
    centres = np.column_stack([marked, ~marked] if words else [marked])
    wide = np.hstack([rows, centres])
    ridge = np.diag([lasting_fit.RIDGE] * width + [0] * centres.shape[1])
    found = np.linalg.solve(wide.T @ wide + ridge, wide.T @ np.where(kinds, 1, -1))[:width]
    line = lasting_fit.line(rows, kinds, marked)
    assert np.allclose(line, found / np.linalg.norm(found))


def test_a_vector_counts_by_its_direction_and_equal_scores_count_half():
    sent = [struct.pack("!hh2f", 2, 0, *vector) for vector in ((3, 4), (0, -2), (0, 0))]
    assert np.allclose(lasting_fit.unit_rows(sent), [[0.6, 0.8], [0, -1], [0, 0]])
    assert lasting_fit._area(np.array([1.0, 2.0]), np.array([1.0, 0.0])) == 0.875


def test_the_figures_come_from_notes_that_the_line_has_not_seen():
    """With marks that mean nothing a line knows its own notes by heart, and no others. Between
    the marks stand the words of a batch, which kept 90 of 100: the parts are even all the same."""
    rng = np.random.default_rng(5)
    marks, words = [(True, True)] * 200 + [(False, True)] * 300, [(True, False)] * 90
    kinds, marked = rng.permutation(marks + words + [(False, False)] * 10).T
    rows = rng.normal(size=(600, 700)).astype(">f4")
    sent = [struct.pack("!hh", 700, 0) + row.tobytes() for row in rows]
    fit = lasting_fit.Fit(sent, kinds, marked)
    by_heart = rows @ np.array(fit.lines[0])
    assert lasting_fit._area(by_heart[kinds], by_heart[~kinds]) > 0.95

    # All notes of one part lie under one floor of its own line, and under no other floor.
    floors = [[-9.0] * 50 for _line in fit.lines]
    for n, share in enumerate(lasting_fit.SHARES, 1):
        floors[n][share - 1] = 9.0
    found = fit.figures(floors)
    assert 0.4 < found["area"] < 0.6
    assert (found["lasting"], found["others"]) == (200, 300)
    assert found["below"] == [[share, 40, 60] for share in (10, 20, 30, 40, 50)]


def test_the_figures_are_those_of_all_five_parts():
    """Four lines tell their parts apart without a fault, and one has it the wrong way round."""
    kinds = [True, False] * 10
    sent = [struct.pack("!hh2f", 2, 0, 1 if lasts else -1, 0) for lasts in kinds]
    for turned in range(1, 6):
        fit = lasting_fit.Fit(sent, kinds, [True] * 20)
        fit.lines[turned] = [-1.0, 0.0]
        found = fit.figures([[0.0] * 50] * 6)
        assert found["area"] == 0.8
        assert found["below"] == [[share, 2, 8] for share in (10, 20, 30, 40, 50)]


def test_the_words_of_a_batch_are_not_judged():
    """They are wrong about every note here, and no figure shows it."""
    kinds, marked = [True, False] * 15, [True] * 20 + [False] * 10
    side = [1 if lasts == mark else -1 for lasts, mark in zip(kinds, marked, strict=True)]
    sent = [struct.pack("!hh2f", 2, 0, x, 0) for x in side]
    found = lasting_fit.Fit(sent, kinds, marked).figures([[0.0] * 50] * 6)
    below = [[share, 0, 10] for share in (10, 20, 30, 40, 50)]
    assert found == {"area": 1, "lasting": 10, "others": 10, "batches": 10, "below": below}


def test_a_planted_direction_is_found_again(monkeypatch):
    marks = _marked(120)
    low = [[-100.0] + [0.0] * (DIM - 1)] * 3  # these would pull the floors down
    _plant(low, trust="verified")
    _plant(low, status="archived")
    _plant(low, model="another-model")
    _plant(low, said_by="owner")
    _plant(low, ord_=1)
    _plant([None])
    before = everything()
    figures, used = lasting_fit.Fit.figures, []

    def spy(fit, floors):
        used.extend(zip(fit.lines, floors, strict=True))
        return figures(fit, floors)

    monkeypatch.setattr(lasting_fit.Fit, "figures", spy)
    learned = lasting.learn(marks)
    assert (everything(), _rows()) == (before, 0), "it reads only"

    direction = np.array(learned.direction)
    assert direction[0] > 0.7 and np.isclose(np.linalg.norm(direction), 1)
    assert learned.figures["area"] > 0.97
    counted = [learned.figures[name] for name in ("lasting", "others", "batches")]
    assert counted == [120, 120, 0]
    shares, lost, gone = zip(*learned.figures["below"], strict=True)
    assert shares == (10, 20, 30, 40, 50) and sorted(gone) == list(gone)
    assert lost[-1] <= 5 and gone[-1] >= 110, "the lower half of the notes are the others"

    assert used[0] == (learned.direction, learned.floors) and len(used) == 6
    for line, floors in used:  # each line is judged by its own
        with db.connect() as conn:
            scores = conn.execute(
                "SELECT 1 - (embedding <=> %s::vector) FROM chunks WHERE item_id = ANY(%s)",
                (json.dumps(line), list(marks)),
            ).fetchall()
        assert np.allclose(floors, np.percentile(np.ravel(scores), range(1, 51)), atol=1e-6)

    one_short = dict(list(marks.items())[21:])
    with pytest.raises(InvalidOperation, match="needs 100 .* 99 lasting ones and 120 others"):
        lasting.learn(one_short)


def _said(monkeypatch, words: dict[int, bool]) -> None:
    """Review batches said this."""
    monkeypatch.setattr(lasting, "verdicts", lambda: words)


@pytest.mark.parametrize("kept", [180, 20])
def test_words_that_lean_to_one_side_do_not_teach_which_notes_are_shown(monkeypatch, kept):
    """Batches take the most shown notes first. Here all of those have a topic of their own, the
    second axis, and a batch kept nine of ten of them, or one of ten."""
    marks = _marked(120)
    vectors = np.random.default_rng(4).normal(size=(200, DIM))
    vectors[:, 1] += 9
    vectors[:kept, 0] += 3
    vectors[kept:, 0] -= 3
    ids = _plant(vectors.tolist())
    alone = lasting.learn(marks).direction
    _said(monkeypatch, dict.fromkeys(ids[:kept], True) | dict.fromkeys(ids[kept:], False))
    learned = lasting.learn(marks).direction
    assert abs(learned[1]) < 0.05, "with one centre for all it is 0.22"
    assert learned[0] > alone[0] + 0.01, "what they say about the notes themselves counts"


@pytest.mark.parametrize("words", [1, 150])
def test_words_of_one_kind_teach_nothing_and_break_nothing(monkeypatch, words):
    marks = _marked(120)
    ids = _plant(np.random.default_rng(4).normal(size=(words, DIM)).tolist())
    alone = lasting.learn(marks)
    for kind in (True, False):
        _said(monkeypatch, dict.fromkeys(ids, kind))
        learned = lasting.learn(marks)
        assert np.allclose(learned.direction, alone.direction)
        assert np.allclose(learned.floors, alone.floors)


def test_it_needs_enough_notes_of_each_kind_with_a_vector(monkeypatch):
    marks = _marked(5) | dict.fromkeys(_plant([[1.0] * DIM] * 2), False)
    monkeypatch.setattr(lasting, "ENOUGH", 6)
    marks |= dict.fromkeys(_plant([None, None]), True) | {10**6: False}
    marks |= dict.fromkeys(_plant([[1.0] * DIM] * 2, model="another-model"), False)
    marks |= dict.fromkeys(_plant([[1.0] * DIM] * 2, ord_=1), True)
    _said(monkeypatch, {item: n < 9 for n, item in enumerate(_plant([[1.0] * DIM] * 18))})
    with pytest.raises(InvalidOperation, match="There are 5 lasting ones and 7 others") as few:
        lasting.learn(marks)
    assert "words of review batches do not count" in str(few.value)
    monkeypatch.setattr(lasting, "ENOUGH", 5)
    figures = lasting.learn(marks).figures
    assert [figures[name] for name in ("lasting", "others", "batches")] == [5, 7, 18]


@pytest.fixture()
def few(monkeypatch) -> dict[int, bool]:
    """Twelve marked notes, which are enough here."""
    monkeypatch.setattr(lasting, "ENOUGH", 5)
    return _marked(6)


@pytest.fixture()
def used(monkeypatch) -> dict[int, bool]:
    """The marks that the last learning used."""
    marks: dict[int, bool] = {}
    vectors = lasting._vectors

    def spy(known):
        marks.clear()
        marks.update(known)
        return vectors(known)

    monkeypatch.setattr(lasting, "_vectors", spy)
    return marks


def test_a_new_mark_beats_an_earlier_one_and_each_of_them_the_word_of_a_batch(few, used):
    earlier, marked, judged, wrong = (note(n)[0] for n in ("earlier", "marked", "judged", "wrong"))
    lasting.save(lasting.learn(few | {earlier: True, marked: False}))
    words = dict.fromkeys((earlier, marked, judged), "old: over") | {wrong: "wrong: no"}
    code = _judged(words)
    learned = lasting.learn({marked: True})
    assert used == few | {earlier: True, marked: True, judged: False}
    counted = [learned.figures[name] for name in ("lasting", "others", "batches")]
    assert counted == [8, 6, 1], "of the mark and the word on a note only the mark"

    lasting.save(learned)
    review_apply.undo_auto_applied(batch=code)
    lasting.learn({})
    assert used == few | {earlier: True, marked: True}, "a row keeps no word of a batch"


def test_the_newest_row_of_the_present_embedder_counts(few, used, monkeypatch):
    assert lasting.newest() is None
    lasting.save(lasting.learn(few))
    marks = {item: not lasts for item, lasts in few.items()}
    turned = lasting.learn(marks)
    number = lasting.save(turned)
    now = lasting.newest()
    assert (now.id, now.figures, _rows()) == (number, turned.figures, 2)

    monkeypatch.setattr(settings, "kb_embed_model", "another-model")
    assert lasting.newest() is None, "its scores would mean nothing"
    with db.transaction() as conn:
        conn.execute("UPDATE chunks SET embed_model = 'another-model'")
    again = lasting.learn({})
    assert used == marks, "it starts from these marks"
    assert lasting.save(again) == lasting.newest().id == number + 1


def test_two_learnings_at_the_same_time_lose_no_mark(few, used):
    first, *_, last = few
    lasting.save(lasting.learn(few))
    corrected = ({first: False}, {last: True})
    for learned in [lasting.learn(marks) for marks in corrected]:
        lasting.save(learned)
    lasting.learn({})
    assert used == few | {first: False, last: True}


def test_without_an_open_note_there_is_no_floor(few):
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived'")
    with pytest.raises(InvalidOperation, match="no open machine note has a vector of"):
        lasting.learn(few)


def test_only_the_owner_learns_and_keeps_it(few):
    learned = lasting.learn(few)
    _token("acme@pc", "acme")
    with as_("acme@pc"):
        for call in (lambda: lasting.learn(few), lambda: lasting.save(learned)):
            with pytest.raises(InvalidOperation, match="owner only"):
                call()
    assert _rows() == 0


# --- which notes make room -----------------------------------------------------


def _line(direction: list[float], floors: list[float], model: str | None = None) -> None:
    """A row of the table as :func:`lasting.save` writes it."""
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO lasting_models (embed_model, direction, floors, good, other, figures) "
            "VALUES (%s, %s::vector, %s, '{}', '{}', '{}')",
            (model or settings.kb_embed_model, json.dumps(direction), floors),
        )


def _axis(sign: int = 1, model: str | None = None) -> None:
    """The first axis for a line. The floor of n percent is n / 100 - 0.5."""
    _line([float(sign)] + [0.0] * (DIM - 1), [n / 100 - 0.5 for n in range(1, 51)], model)


def _at(score: float) -> list[float]:
    """A vector with this score on the line of :func:`_axis`."""
    return [score, math.sqrt(1 - score**2)] + [0.0] * (DIM - 2)


@pytest.fixture()
def thirty(monkeypatch) -> None:
    monkeypatch.setattr(settings, "kb_lasting_share", 30)


@pytest.fixture()
def asked(monkeypatch) -> list[tuple[str, object]]:
    """Every statement that is run from here on, with its values."""
    statements: list[tuple[str, object]] = []
    execute = psycopg.Cursor.execute

    def spy(cursor, query, params=None, **options):
        if query != "SELECT current_schema()":  # only a connection of a test asks this
            statements.append((query, params))
        return execute(cursor, query, params, **options)

    monkeypatch.setattr(psycopg.Cursor, "execute", spy)
    return statements


def test_the_notes_that_score_under_the_floor_make_room(thirty, monkeypatch):
    _axis(sign=-1)  # an older line, which does not count any more
    _axis()
    scores = (-0.9, -0.21, -0.19, 0, 0.9, -1)  # 0 lies on the floor of 50 percent, not under it
    lowest, under, over, on, high, not_asked = _plant([_at(score) for score in scores])
    asked_for = [high, on, over, under, lowest, 10**9]
    assert lasting.passing(asked_for) == {lowest, under}
    three = {lowest, under, over}
    for share, expected in ((1, {lowest}), (28, {lowest}), (32, three), (50, three)):
        monkeypatch.setattr(settings, "kb_lasting_share", share)
        assert lasting.passing(asked_for) == expected, share
    assert lasting.passing({not_asked}) == {not_asked}
    assert [lasting.place(item).percent for item in (over, on)] == [32, None]


def test_each_of_these_keeps_a_note_in_its_place(thirty, monkeypatch):
    low = [_at(-1)]
    stay = {
        "confirmed": _plant(low, trust="verified"),
        "an answer of the owner": _plant(low, said_by="owner"),
        "an answer, nobody knows of whom": _plant(low, said_by=None),
        "young": _plant(low, days=2.9),
        "archived": _plant(low, status="archived"),
        "no vector": _plant([None]),
        "a vector of another embedder": _plant(low, model="another-model"),
        "not its first chunk": _plant(low, ord_=1),
    }
    goes = _plant(low, days=3.1)
    everyone = [item for (item,) in (*stay.values(), goes)]
    assert lasting.passing(everyone) == set(), "nothing is learned"
    _axis(model="another-model")
    assert lasting.passing(everyone) == set(), "nothing is learned for this embedder"
    _axis()
    assert lasting.passing(everyone) == set(goes)
    monkeypatch.setattr(settings, "kb_embed_model", "another-model")
    assert lasting.passing(everyone) == set(stay["a vector of another embedder"])


def test_one_statement_asks_for_all_notes_and_binds_their_numbers(thirty, asked, monkeypatch):
    _axis()
    ids = _plant([_at(-1), _at(-1), _at(1)])
    asked.clear()
    assert lasting.passing(ids) == set(ids[:2])
    (timeout, _), (query, values) = asked
    assert timeout == "SET LOCAL statement_timeout = '1s'"
    assert values["ids"] == ids and values["share"] == 30
    assert "30" not in query and "%(ids)s" in query

    asked.clear()
    assert lasting.passing([]) == set()
    monkeypatch.setattr(settings, "kb_lasting_share", 0)
    assert lasting.passing(ids) == set()
    assert asked == []


def test_the_share_is_a_percentage_up_to_50():
    assert Settings(_env_file=None).kb_lasting_share == 0
    assert Settings(_env_file=None, kb_lasting_share="50").kb_lasting_share == 50
    for wrong in (-1, 51, 0.3, "a third"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, kb_lasting_share=wrong)


# --- what recall does with it --------------------------------------------------

PROMPT = "why does the gearbox relay stall again"


@pytest.fixture()
def matching(monkeypatch) -> list[int]:
    """Six machine notes of last week that match :data:`PROMPT`, the best match first."""
    monkeypatch.setattr(recall, "_shown", recall._Shown())
    for n in range(6):
        body = f"The gearbox relay stalls: {n}."
        ingest("acme", "gotcha", f"Gearbox relay {n}", body, trust="unverified")
    with db.transaction() as conn:
        conn.execute("UPDATE items SET created_at = created_at - interval '7 days'")
    return _found()


def _found() -> list[int]:
    return [hit.item_id for hit in search.search(PROMPT, boost_project="acme", tool=None)]


def _lie_low(low: Collection[int]) -> None:
    """A line on which these notes lie under every floor, and the others above."""
    with db.connect() as conn:
        rows = conn.execute("SELECT item_id, embedding::real[] FROM chunks").fetchall()
    direction = sum(np.array(vector) * (-1 if item in low else 1) for item, vector in rows)
    _line(direction.tolist(), [0.0] * 50)


def _read() -> list[int]:
    """The notes in access_log."""
    with db.connect() as conn:
        rows = conn.execute("SELECT item_id FROM access_log ORDER BY id").fetchall()
    return [item for (item,) in rows]


def test_the_next_hit_takes_the_place_of_a_note_of_one_day(matching, thirty):
    a, b, c, d, e, f = matching
    _lie_low([a, c])
    said = recall.recall("prompt", PROMPT, "acme", "s1")
    assert (said.ids, said.left_out) == ([b, d, e], 2)
    assert _read() == said.ids, "a note that was left out was not read"
    assert said.text.count("\n- [") == 3 and all(f" id {i}]" in said.text for i in said.ids)
    assert _found() == matching, "a search leaves nothing out"


@pytest.mark.parametrize(
    ("low", "lines"),
    [
        ("abcdef", "ab"),  # the best two, in their order
        ("abcef", "da"),  # the one that lasts comes first
        ("acdf", "be"),
        ("bcdef", "ab"),
        ("def", "abc"),
        ("", "abc"),
    ],
)
def test_two_lines_stay(matching, thirty, low, lines):
    names = dict(zip("abcdef", matching, strict=True))
    _lie_low([names[name] for name in low])
    said = recall.recall("prompt", PROMPT, "acme")
    assert said.ids == [names[name] for name in lines]
    assert said.left_out == len(low) - len(set(low) & set(lines))


def test_the_only_note_stays(matching, thirty):
    only = matching[2]
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id <> %s", (only,))
    _lie_low(matching)
    said = recall.recall("prompt", PROMPT, "acme")
    assert (said.ids, said.left_out) == ([only], 0)


def test_no_other_low_note_takes_the_place_of_one_shown_before(matching, thirty):
    a, b, c, d, e, f = matching
    _lie_low([a, b, c, d, e])
    assert recall.recall("prompt", PROMPT, "acme", "s1").ids == [f, a]
    again = recall.recall("prompt", PROMPT, "acme", "s1")
    assert (again.ids, again.text, again.left_out) == ([], "", 6)


def test_the_start_of_a_session_and_no_setting_change_nothing(matching, asked, monkeypatch):
    _lie_low(matching)
    answers, statements, looked_at = {}, {}, {}
    for share in (0, 1):
        monkeypatch.setattr(settings, "kb_lasting_share", share)
        for event in recall.PLACES:
            asked.clear()
            answers[event, share] = recall.recall(event, PROMPT, "acme")
            statements[event, share] = [query for query, _values in asked]
            ((hits, _length),) = [values for query, values in asked if "length(body) <=" in query]
            looked_at[event, share] = len(hits)
    assert looked_at == {("prompt", 0): 3, ("start", 0): 5, ("prompt", 1): 2, ("start", 1): 5}
    assert answers["prompt", 0].ids == matching[:3] and answers["prompt", 0].left_out == 0
    assert answers["start", 0] == answers["start", 1] and len(answers["start", 0].ids) == 5
    assert statements["start", 0] == statements["start", 1]

    assert answers["prompt", 1].ids == matching[:2]
    more = [q for q in statements["prompt", 1] if "lasting_models" in q or "statement_timeout" in q]
    assert len(more) == 2
    assert [q for q in statements["prompt", 1] if q not in more] == statements["prompt", 0]


def test_a_prompt_with_only_notes_shown_before_reads_no_bodies(matching, asked):
    assert recall.recall("prompt", PROMPT, "acme", "s1").ids == matching[:3]
    asked.clear()
    assert recall.recall("prompt", PROMPT, "acme", "s1").ids == []
    assert not any("length(body) <=" in query for query, _ in asked)


def test_a_prompt_does_not_wait_for_the_lasting_table(matching, thirty):
    _lie_low(matching)
    with db.connect() as other:
        other.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")
        other.execute("LOCK TABLE lasting_models IN ACCESS EXCLUSIVE MODE")
        began = time.monotonic()
        assert recall.recall("prompt", PROMPT, "acme").ids == matching[:3]
        assert time.monotonic() - began < 5
        other.rollback()
        other.execute("LOCK TABLE lasting_models IN EXCLUSIVE MODE")
        assert recall.recall("prompt", PROMPT, "acme").ids == matching[:2]


@pytest.mark.parametrize("fault", ["no table", "no floors", "no database"])
def test_what_is_broken_here_costs_a_session_nothing(matching, thirty, fault, monkeypatch, caplog):
    if fault == "no floors":
        _line([1.0] * DIM, [])
    else:
        _lie_low(matching)
    if fault == "no table":
        newest = lasting._NEWEST.replace("lasting_models", "no_such_table")
        monkeypatch.setattr(lasting, "_NEWEST", newest)
    elif fault == "no database":

        def refused():
            assert db._retry_override.get() == 0, "it must not wait for a minute"
            raise psycopg.OperationalError("Connection refused")

        monkeypatch.setattr(lasting, "connect", refused)
    said = recall.recall("prompt", PROMPT, "acme")
    assert (said.ids, said.left_out) == (matching[:3], 0)
    warned = [r.getMessage() for r in caplog.records if r.name == "kbcore.lasting"]
    assert len(warned) == (fault != "no floors") and "\n" not in "".join(warned)


# --- the command ---------------------------------------------------------------


def _kb(*argv: object, exit_code: int = 0) -> str:
    """What ``kb lasting ...`` prints."""
    result = CliRunner().invoke(app, ["lasting", *map(str, argv)])
    assert result.exit_code == exit_code, result.output
    return result.output


def test_learn_writes_nothing_without_apply(few, tmp_path, monkeypatch):
    marks = tmp_path / "marks.jsonl"
    lines = [json.dumps({"id": item, "lasting": lasts}) for item, lasts in few.items()]
    marks.write_text("\n".join(lines))
    before = everything()
    dry = _kb("learn", "--marks", marks)
    assert (_rows(), everything()) == (0, before) and len(dry.splitlines()) == 9
    assert dry.startswith(
        "learned from 12 marked notes (6 lasting, 6 others) and 0 notes of review batches\n"
        "judged on the marked notes alone: area under the curve "
    )
    assert dry.count(" % | ") == 5 and dry.endswith(
        "Nothing is written. --apply uses it from now on.\n"
    )

    monkeypatch.setattr(settings, "kb_lasting_share", 30)
    figures = dry.partition("Nothing")[0]
    applied = _kb("learn", "--marks", marks, "--apply")
    now = "KB_LASTING_SHARE is 30 (the lowest 30 percent when learned)\n"
    assert applied == figures + now and _rows() == 1 and everything() == before
    when = f"{lasting.newest().made_at:%Y-%m-%d} for {settings.kb_embed_model}"
    today = (
        "Today 4 of 12 open machine notes older than 3 days with a score lie below the floor "
        "(33.3%).\n"
    )
    assert _kb("show") == applied.replace("learned from", f"learned on {when} from") + today
    assert _kb("learn") == dry, "the marks of the time before are enough"

    marks.write_bytes(b'{"id": 1, "lasting": true}\n\xff')
    assert "line 2 is not of the form" in _kb("learn", "--marks", marks, "--apply", exit_code=1)
    monkeypatch.setattr(lasting, "ENOUGH", 7)
    assert "There are 6 lasting ones and 6 others" in _kb("learn", "--apply", exit_code=1)
    assert _rows() == 1


def test_learn_says_what_it_could_not_use(few, tmp_path):
    """Marks that taught nothing, and open machine notes that no floor knows of yet."""
    marks = tmp_path / "marks.jsonl"
    bare = _plant([None] * 2) + _plant([[1.0] * DIM], model="another-model")
    _plant([[1.0] * DIM], ord_=1)  # only a later part of it has a vector
    _plant([None], trust="verified")
    _plant([None], said_by="owner")
    _plant([None], status="archived")
    given = few | dict.fromkeys(bare[1:], True) | {10**6: False}
    marks.write_text("\n".join(json.dumps({"id": i, "lasting": x}) for i, x in given.items()))
    idle = f"3 marks taught nothing: their notes have no vector of {settings.kb_embed_model}, "
    open_ = f"4 open machine notes have no vector of {settings.kb_embed_model} yet. "
    end = [idle + "or are not there", open_ + "Learn again once they have"]
    assert _kb("learn", "--marks", marks, "--apply").splitlines()[-3:-1] == end
    assert _kb("learn").splitlines()[-3:-1] == end, "the marks of the time before count too"
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id <> ALL(%s)", (list(few),))
    assert _kb("learn").splitlines()[-2] == end[0]


def test_show_prints_how_much_of_each_kind_goes(monkeypatch):
    _axis()
    below = [[10, 12, 60], [30, 120, 150]]
    figures = {"area": 0.7912, "lasting": 1200, "others": 300, "batches": 5000, "below": below}
    with db.transaction() as conn:
        conn.execute(
            "UPDATE lasting_models SET made_at = '2026-12-01T12:00Z', figures = %s",
            (json.dumps(figures),),
        )
    assert _kb("show").splitlines() == [
        f"learned on 2026-12-01 for {settings.kb_embed_model} from 1,500 marked notes "
        "(1,200 lasting, 300 others) and 5,000 notes of review batches",
        "judged on the marked notes alone: area under the curve 0.791 "
        "(0.5 is chance, 1 is never wrong)",
        "share | lasting notes lost | others gone",
        " 10 % |            12 (1%) |    60 (20%)",
        " 30 % |          120 (10%) |   150 (50%)",
        "KB_LASTING_SHARE is 0: no note makes room",
    ]
    monkeypatch.setattr(settings, "kb_lasting_share", 30)
    _plant([_at(-1)], days=2)
    assert _kb("show").endswith("No open machine notes older than 3 days have a score today.\n")
    _plant([_at(-1), _at(1)])
    assert _kb("show").endswith("below the floor (50.0%).\n")
    _plant([_at(1), _at(1)])
    assert _kb("show").endswith("below the floor (25.0%).\n")


def test_show_says_what_to_do_when_nothing_is_learned_for_the_embedder(monkeypatch):
    _axis(model="another-model")
    text = f"nothing is learned for {settings.kb_embed_model}. First: kb lasting learn --apply\n"
    assert _kb("show") == _kb("show", "--lowest", 5) == _kb("show", "--item", 1) == text
    monkeypatch.setattr(settings, "kb_lasting_share", 30)
    assert _kb("show") == f"KB_LASTING_SHARE is 30, but no note makes room: {text}"


def test_show_names_the_lowest_notes_that_somebody_was_shown():
    _axis()
    score = {name: n / 10 - 0.5 for n, name in enumerate("abcdef")}
    notes = dict(zip(score, _plant([_at(s) for s in score.values()]), strict=True))
    confirmed = _plant([_at(-1)], trust="verified")[0]
    (nowhere,) = _plant([[0.0] * DIM])  # it has no direction, so it does not lie low
    for item in (nowhere, notes["f"], notes["d"], notes["c"], notes["b"], confirmed):
        shown(item)
    shown(notes["a"], days_ago=31)
    shown(notes["e"], tool="mcp.kb_get")  # opened by its number
    secret = "ghp_" + "0" * 36
    with db.transaction() as conn:
        conn.execute(
            "UPDATE items SET title = %s, created_at = '2026-12-01T12:00Z' WHERE id = %s",
            (f"two\nlines {secret}", notes["b"]),
        )
    lines = _kb("show", "--lowest", 3).splitlines()
    assert [int(line.split()[0]) for line in lines] == [notes["b"], notes["c"], notes["d"]]
    assert lines[0].split(maxsplit=3)[1:3] == ["acme", "2026-12-01"]
    assert "  two lines [HIDDEN:" in lines[0] and secret not in lines[0]
    everyone = [int(line.split()[0]) for line in _kb("show", "--lowest", 9).splitlines()]
    assert everyone == [notes[name] for name in "bcdf"] + [nowhere]


def test_show_says_where_a_note_lies_or_why_nowhere(thirty):
    _axis()
    low, high = _plant([_at(-0.215), _at(0.4)])
    (young,) = _plant([_at(-0.9)], days=2.9)
    (young_and_high,) = _plant([_at(0.9)], days=2.9)
    now = "KB_LASTING_SHARE is 30 (the lowest 30 percent when learned)\n"
    said = {
        low: "is among the lowest 29 percent",
        young: "is among the lowest 1 percent, but it stays: it is not 3 days old yet",
        high: "is above the lowest 50 percent",
        young_and_high: "is above the lowest 50 percent",
        _plant([_at(-1)], trust="verified")[0]: "has no place: it is confirmed",
        _plant([_at(-1)], said_by="owner")[0]: "has no place: it is an answer of the owner",
        _plant([_at(-1)], status="archived")[0]: "has no place: it is archived",
        _plant([None])[0]: f"has no place: it has no vector of {settings.kb_embed_model}",
    }
    for item, where in said.items():
        assert _kb("show", "--item", item) == f"note {item} {where}\n{now}"
        assert (item in lasting.passing([item])) == (item == low), "it is what recall does"
    assert "note 99999 does not exist" in _kb("show", "--item", 99999, exit_code=1)


def test_a_server_for_public_projects_names_no_other_note(monkeypatch):
    _axis()
    (item,) = _plant([_at(-1)])
    shown(item)
    assert _kb("show", "--lowest", 3) and lasting.place(item).percent == 1
    monkeypatch.setattr(settings, "kb_public_only", True)
    assert _kb("show", "--lowest", 3) == ""
    assert "does not exist" in _kb("show", "--item", item, exit_code=1)
