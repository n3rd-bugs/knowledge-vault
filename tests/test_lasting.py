"""Which machine notes were of use on one day only (kbcore.lasting): the marks, the learning and
what is done with it. Real DB in kb_test. The vectors are planted: noise, and on the first axis
how much a note is of the lasting kind."""

from __future__ import annotations

import json
import os
import struct

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # on a busy machine many threads take minutes
import numpy as np
import pytest

from kbcore import db, lasting, lasting_fit, review, review_apply, review_batch
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from tests.review_batch_notes import answer, carried_out, close_to_x, everything, note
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
    **meta: str,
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


def test_the_latest_word_on_a_note_counts():
    first, _qid = note("first")
    _judged({})
    assert lasting.verdicts() == {first: True}
    second, _qid = note("second")
    later = _judged({first: "old: over by now"})  # it was there as a note with a known answer
    assert lasting.verdicts() == {first: False, second: True}
    review_apply.undo_auto_applied(batch=later)
    assert lasting.verdicts() == {first: True}


# --- learning ------------------------------------------------------------------


@pytest.mark.parametrize(("notes", "width"), [(30, 50), (50, 30)])
def test_both_ways_of_solving_give_the_same_line(notes, width):
    rows, kinds = np.random.default_rng(7).normal(size=(notes, width)), np.arange(notes) % 3 == 0
    z, t = rows - rows.mean(axis=0), np.where(kinds, 1.0, -1.0)
    t -= t.mean()
    ridge = lasting_fit.RIDGE
    by_notes = z.T @ np.linalg.solve(z @ z.T + ridge * np.eye(notes), t)
    by_width = np.linalg.solve(z.T @ z + ridge * np.eye(width), z.T @ t)
    for found in (by_notes, by_width):
        assert np.allclose(lasting_fit.line(rows, kinds), found / np.linalg.norm(found))


def test_the_figures_come_from_notes_that_the_line_has_not_seen():
    """With marks that mean nothing a line knows its own notes by heart, and no others."""
    rng = np.random.default_rng(5)
    kinds = rng.permutation([True] * 200 + [False] * 300)
    rows = rng.normal(size=(500, 600)).astype(">f4")
    fit = lasting_fit.Fit([struct.pack("!hh", 600, 0) + row.tobytes() for row in rows], kinds)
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


def test_a_planted_direction_is_found_again():
    marks = _marked(120)
    low = [[-100.0] + [0.0] * (DIM - 1)] * 3  # these would pull the floors down
    _plant(low, trust="verified")
    _plant(low, status="archived")
    _plant(low, model="another-model")
    _plant(low, said_by="owner")
    _plant(low, ord_=1)
    _plant([None])
    before = everything()
    learned = lasting.learn(marks)
    assert (everything(), _rows()) == (before, 0), "it reads only"

    direction = np.array(learned.direction)
    assert direction[0] > 0.7 and np.isclose(np.linalg.norm(direction), 1)
    assert learned.figures["area"] > 0.97
    assert (learned.figures["lasting"], learned.figures["others"]) == (120, 120)
    shares, lost, gone = zip(*learned.figures["below"], strict=True)
    assert shares == (10, 20, 30, 40, 50) and sorted(gone) == list(gone)
    assert lost[-1] <= 5 and gone[-1] >= 110, "the lower half of the notes are the others"

    with db.connect() as conn:
        scores = conn.execute(
            "SELECT 1 - (embedding <=> %s::vector) FROM chunks WHERE item_id = ANY(%s)",
            (json.dumps(learned.direction), list(marks)),
        ).fetchall()
    assert np.allclose(learned.floors, np.percentile(np.ravel(scores), range(1, 51)), atol=1e-6)


def test_it_needs_enough_notes_of_each_kind_with_a_vector(monkeypatch):
    marks = _marked(5)
    monkeypatch.setattr(lasting, "ENOUGH", 6)
    marks |= dict.fromkeys(_plant([None, None]), True) | {10**6: False}
    marks |= dict.fromkeys(_plant([[1.0] * DIM] * 2, model="another-model"), False)
    with pytest.raises(InvalidOperation, match="There are 5 lasting ones and 5 others"):
        lasting.learn(marks)
    monkeypatch.setattr(lasting, "ENOUGH", 5)
    assert lasting.learn(marks).figures["lasting"] == 5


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


def test_a_new_mark_beats_a_verdict_and_that_beats_an_earlier_mark(few, used):
    earlier, judged, marked = (note(name)[0] for name in ("earlier", "judged", "marked"))
    three = dict.fromkeys((earlier, judged, marked), True)
    lasting.save(lasting.learn(few | three))
    code = _judged({earlier: "wrong: no", judged: "old: over", marked: "old: over"})
    learned = lasting.learn({marked: True})
    assert used == few | three | {judged: False}
    assert learned.figures["lasting"] + learned.figures["others"] == len(used)

    lasting.save(learned)
    review_apply.undo_auto_applied(batch=code)
    lasting.learn({})
    assert used == few | three, "what the batch said is not among the marks that a row keeps"


def test_the_newest_row_of_the_present_embedder_counts(few, monkeypatch):
    assert lasting.newest() is None
    lasting.save(lasting.learn(few))
    turned = lasting.learn({item: not lasts for item, lasts in few.items()})
    number = lasting.save(turned)
    now = lasting.newest()
    assert (now.id, now.figures, _rows()) == (number, turned.figures, 2)

    monkeypatch.setattr(settings, "kb_embed_model", "another-model")
    assert lasting.newest() is None, "its scores would mean nothing"
    with db.transaction() as conn:
        conn.execute("UPDATE chunks SET embed_model = 'another-model'")
    again = lasting.learn({})
    assert (again.good, again.other) == (turned.good, turned.other), "it starts from these marks"
    assert lasting.save(again) == lasting.newest().id == number + 1


def test_only_the_owner_keeps_a_learning(few):
    learned = lasting.learn(few)
    _token("acme@pc", "acme")
    with as_("acme@pc"), pytest.raises(InvalidOperation, match="owner only"):
        lasting.save(learned)
    assert _rows() == 0
