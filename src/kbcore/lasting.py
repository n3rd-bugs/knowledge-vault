"""kbcore.lasting — machine notes that were of use on one day only (PLAN.md §7.2).

Many notes that the local model writes tell the state of a past day: a finished step, an old to-do
list. No word in them says so reliably, but the vector that each note has anyway does, a little: a
straight line through the vectors, learned from notes that readers marked, tells the two kinds
apart. A note's SCORE is the cosine between the vector of its first chunk and that line. It is
right about many notes together, not about a single one: none is archived or changed by it.

* :func:`learn` reads only, :func:`save` writes one row of ``lasting_models``. The newest row of
  the present embedder counts. No row is changed or removed.
* :func:`passing` names the notes that lie lowest. Only :mod:`kbcore.recall` asks for them, about
  notes that nobody asked for. No search leaves one out.
* :func:`newest`, :func:`lowest` and :func:`place` are for ``kb lasting show``.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NamedTuple

import psycopg
from psycopg.types.json import Jsonb

from kbcore import review_batch, scope
from kbcore.config import settings
from kbcore.db import connect, fail_fast, transaction
from kbcore.errors import DatabaseUnavailable, InvalidOperation, NotFound
from kbcore.read_mask import masked

logger = logging.getLogger("kbcore.lasting")

_LEARNING = "learning which notes last"  # what only the owner may do
#: So many marks of each kind are needed. The words of review batches do not count for this: only
#: marks are judged, and few of them would say little about how well the line does.
ENOUGH = 100
#: What tells the state of a day is still of use right after it.
YOUNG = timedelta(days=3)

# An open machine note. An answer of the owner is none.
_OPEN = "i.status = 'active' AND s.trust = 'unverified' AND NOT (i.meta ? 'said_by')"
_WHEN = "coalesce((i.meta->>'said_at')::timestamptz, i.created_at)"
# These notes with the vector of their first chunk.
_NOTES = f"""
    notes AS (
      SELECT i.id, i.project, i.title, i.created_at, {_WHEN} AS said_at, c.embedding
      FROM items i
      JOIN sources s ON s.id = i.source_id
      JOIN chunks c ON c.item_id = i.id AND c.ord = 0
      WHERE {_OPEN} AND c.embed_model = %(model)s AND c.embedding IS NOT NULL
    )"""  # noqa: S608 — a constant fragment
_NEWEST = """
    newest AS (
      SELECT * FROM lasting_models WHERE embed_model = %(model)s ORDER BY id DESC LIMIT 1
    )"""
_BELOW = "1 - (notes.embedding <=> newest.direction) < newest.floors[%(share)s]"


@dataclass(frozen=True)
class Learned:
    """What one learning found, for :func:`save`."""

    embed_model: str
    direction: list[float]
    floors: list[float]  # the first: 1 percent of the open machine notes score lower
    good: list[int]  # the marks that were handed in for it
    other: list[int]
    figures: dict[str, Any]  # of kbcore.lasting_fit.Fit
    idle: int  # marks that taught nothing: their note has no vector of the embedder, or is gone
    bare: int  # open machine notes without a vector of it, which no floor knows of


class Newest(NamedTuple):
    """The learning that counts."""

    id: int
    made_at: datetime
    figures: dict[str, Any]


class Place(NamedTuple):
    """Where a note lies among the open machine notes."""

    percent: int | None  # the smallest share that takes it; None if it is above 50, or nowhere
    why: str  # why it has no place, or stays all the same; "" if nothing says so


# --- the marks -----------------------------------------------------------------


def read_marks(text: str) -> dict[int, bool]:
    """Marks from a file, one in a line: ``{"id": 123, "lasting": true}``."""
    marks: dict[int, bool] = {}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            mark = json.loads(line)
        except (ValueError, RecursionError):
            mark = None
        if not isinstance(mark, dict) or mark.keys() != {"id", "lasting"}:
            mark = {"id": None, "lasting": None}
        item_id, lasting = mark["id"], mark["lasting"]
        if type(item_id) is not int or type(lasting) is not bool or not 0 < item_id < 2**63:
            raise InvalidOperation(f'line {n} is not of the form {{"id": 123, "lasting": true}}')
        if marks.setdefault(item_id, lasting) != lasting:
            raise InvalidOperation(f"line {n}: note {item_id} has two different marks")
    return marks


def verdicts() -> dict[int, bool]:
    """What strong models said about notes in review batches (:mod:`kbcore.review_verdicts`), the
    latest word on each: ``keep`` and ``confirm`` are lasting, ``noise`` and ``old`` are not.
    ``wrong`` and ``dup`` say nothing about it. A word counts only while what its batch did stands.
    To ask which batches were taken back is not enough: another batch, a dismissal and the night
    write over that. The words are those of the models: what a person decides later about a note,
    also the no to one that was worth a yes, does not change them."""
    with connect() as conn:
        rows = conn.execute(
            """
            WITH said AS (
              SELECT rq.id, rq.item_id, b.key AS batch, b.value AS stamp,
                     b.value->>'verdict' AS word,
                     -- It closed the row, or left it open for the owner's yes.
                     (rq.resolved AND rq.detail->'auto_resolution'->>'batch' = b.key
                        AND NOT rq.detail->'auto_resolution' ? 'undone_at')
                       OR rq.detail->'confirm'->>'batch' = b.key AS stands
              FROM review_queue rq, jsonb_each(rq.detail->'batches') b
            )
            SELECT DISTINCT ON (item_id) item_id, word IN ('keep', 'confirm')
            FROM said
            WHERE word IN ('keep', 'confirm', 'noise', 'old')
              -- With a row whose answer is known it does nothing: there its other rows tell.
              AND (stands OR stamp ? 'expect' AND batch IN (SELECT batch FROM said WHERE stands))
            ORDER BY item_id, (stamp->>'at')::timestamptz DESC, id DESC
            """
        ).fetchall()
    return dict(rows)


# --- learning ------------------------------------------------------------------


def learn(marks: dict[int, bool]) -> Learned:
    """Learn the line from ``marks``, those of the rows so far, of whatever embedder, and the
    :func:`verdicts`. Where they disagree about a note, the first of these counts. Reads only."""
    scope.require_owner(_LEARNING)
    # One core is enough, and numpy would take all of them (as in kbcore.lead_pairs).
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    from kbcore.lasting_fit import Fit

    marked = _marks_before() | marks
    known = verdicts() | marked
    vectors = _vectors(known)
    taught = [marked[item_id] for item_id, _ in vectors if item_id in marked]
    good, other = taught.count(True), taught.count(False)
    if min(good, other) < ENOUGH:
        raise InvalidOperation(
            f"learning needs {ENOUGH} marked notes of each kind with a vector of "
            f"{settings.kb_embed_model}. There are {good} lasting ones and {other} others. "
            "The words of review batches do not count here"
        )
    fit = Fit(
        [vector for _, vector in vectors],
        [known[item_id] for item_id, _ in vectors],
        [item_id in marked for item_id, _ in vectors],
    )
    floors = _floors(fit.lines)
    return Learned(
        embed_model=settings.kb_embed_model,
        direction=fit.lines[0],
        floors=floors[0],
        # Without the verdicts: they are read anew each time, because a batch can be taken back.
        good=sorted(item_id for item_id, lasts in marks.items() if lasts),
        other=sorted(item_id for item_id, lasts in marks.items() if not lasts),
        figures=fit.figures(floors),
        idle=len(marked) - len(taught),
        bare=_bare(),
    )


def save(learned: Learned) -> int:
    """From now on this one counts. Returns the number of its row."""
    scope.require_owner(_LEARNING)
    with transaction() as conn:
        return conn.execute(
            "INSERT INTO lasting_models (embed_model, direction, floors, good, other, figures) "
            "VALUES (%s, %s::vector, %s, %s, %s, %s) RETURNING id",
            (
                learned.embed_model,
                json.dumps(learned.direction),
                learned.floors,
                learned.good,
                learned.other,
                Jsonb(learned.figures),
            ),
        ).fetchone()[0]


def newest() -> Newest | None:
    """The learning that counts; None if there is none for the present embedder."""
    with connect() as conn:
        row = conn.execute(
            f"WITH {_NEWEST} SELECT id, made_at, figures FROM newest",  # noqa: S608
            {"model": settings.kb_embed_model},
        ).fetchone()
    return Newest(*row) if row else None


def _marks_before() -> dict[int, bool]:
    """The marks of all rows. Where two differ about a note, the later row counts."""
    marks: dict[int, bool] = {}
    with connect() as conn:
        for good, other in conn.execute("SELECT good, other FROM lasting_models ORDER BY id"):
            marks |= dict.fromkeys(good, True) | dict.fromkeys(other, False)
    return marks


def _vectors(ids: Collection[int]) -> list[tuple[int, bytes]]:
    """Of the notes that have one, whatever became of them: an archived note teaches as well."""
    with connect() as conn, conn.cursor(binary=True) as cur:
        return cur.execute(
            "SELECT item_id, vector_send(embedding) FROM chunks "
            "WHERE item_id = ANY(%(ids)s) AND ord = 0 AND embed_model = %(model)s "
            "AND embedding IS NOT NULL ORDER BY item_id",
            {"ids": list(ids), "model": settings.kb_embed_model},
        ).fetchall()


def _bare() -> int:
    """How many open machine notes have no vector of the present embedder."""
    with connect() as conn:
        return conn.execute(
            f"""
            SELECT count(*) FROM items i JOIN sources s ON s.id = i.source_id
            WHERE {_OPEN} AND NOT EXISTS (
              SELECT 1 FROM chunks c WHERE c.item_id = i.id AND c.ord = 0
                AND c.embed_model = %(model)s AND c.embedding IS NOT NULL)
            """,  # noqa: S608 — a constant fragment
            {"model": settings.kb_embed_model},
        ).fetchone()[0]


def _floors(lines: list[list[float]]) -> list[list[float]]:
    """For each line the scores that 1, 2, ... 50 percent of the open machine notes lie below."""
    each = ", ".join(
        "percentile_cont(%(shares)s::float8[]) WITHIN GROUP "
        f"(ORDER BY 1 - (embedding <=> %(line{n})s::vector))"
        for n in range(len(lines))
    )
    values = {f"line{n}": json.dumps(line) for n, line in enumerate(lines)}
    with connect() as conn:
        row = conn.execute(
            f"WITH {_NOTES} SELECT {each} FROM notes",  # noqa: S608 — constant fragments
            {**values, "shares": [n / 100 for n in range(1, 51)], "model": settings.kb_embed_model},
        ).fetchone()
    if row[0] is None:
        raise InvalidOperation(f"no open machine note has a vector of {settings.kb_embed_model}")
    return list(row)


# --- what is done with it ------------------------------------------------------


def passing(ids: Collection[int]) -> set[int]:
    """Those of these notes that most likely were of use on one day only: open machine notes,
    older than :data:`YOUNG`, that score under the floor of KB_LASTING_SHARE percent. None while
    that is 0 or while nothing is learned for the present embedder. None either when the database
    fails: a session must not miss its other notes for this."""
    if not settings.kb_lasting_share or not ids:
        return set()
    try:
        with fail_fast(), connect() as conn:
            conn.execute("SET LOCAL statement_timeout = '1s'")
            rows = conn.execute(
                f"""
                WITH {_NOTES}, {_NEWEST}
                SELECT notes.id FROM notes, newest
                WHERE notes.id = ANY(%(ids)s) AND notes.said_at < now() - %(young)s
                  AND {_BELOW}
                """,  # noqa: S608 — constant fragments; every value is bound
                {
                    "ids": list(ids),
                    "young": YOUNG,
                    "share": settings.kb_lasting_share,
                    "model": settings.kb_embed_model,
                },
            ).fetchall()
    except (psycopg.Error, DatabaseUnavailable) as e:
        why = str(e).partition("\n")[0]
        logger.warning("no note makes room, because the lasting ones cannot be told: %s", why)
        return set()
    return {item_id for (item_id,) in rows}


# --- looking at it -------------------------------------------------------------


def below_today() -> tuple[int, int]:
    """How many lie below the saved floor, and how many are old enough to make room."""
    scope.require_owner()
    wall, values = scope.project_predicate_named("notes.project")
    with connect() as conn:
        return conn.execute(
            f"""
            WITH {_NOTES}, {_NEWEST}
            SELECT count(*) FILTER (WHERE {_BELOW}), count(*) FROM notes, newest
            WHERE notes.said_at < now() - %(young)s AND {wall or "true"}
            """,  # noqa: S608 — constant fragments
            {
                **values,
                "model": settings.kb_embed_model,
                "share": settings.kb_lasting_share,
                "young": YOUNG,
            },
        ).fetchone()


@masked
def lowest(count: int) -> list[tuple[int, str, datetime, str]]:
    """Of the open machine notes that somebody was shown in the last 30 days the ``count`` with
    the lowest score: number, project, date and title."""
    wall, values = scope.project_predicate_named("notes.project")
    with connect() as conn:
        return conn.execute(
            f"""
            WITH {_NOTES}, {_NEWEST}
            SELECT notes.id, notes.project, notes.created_at, notes.title FROM notes, newest
            WHERE {wall or "true"} AND notes.id IN (
              SELECT item_id FROM access_log
              WHERE ts > now() - %(window)s AND tool = ANY(%(places)s))
            ORDER BY 1 - (notes.embedding <=> newest.direction), notes.id LIMIT %(count)s
            """,  # noqa: S608 — constant fragments; every value is bound
            {
                **values,
                "model": settings.kb_embed_model,
                "window": review_batch.WINDOW,
                "places": list(review_batch.PLACES),
                "count": count,
            },
        ).fetchall()


def place(item_id: int) -> Place:
    """Where a note lies, or why it has no place."""
    wall, values = scope.project_predicate_named("i.project")
    with connect() as conn:
        row = conn.execute(
            f"""
            WITH {_NEWEST}
            SELECT i.status, s.trust, i.meta ? 'said_by', c.id IS NOT NULL,
                   {_WHEN} < now() - %(young)s,
                   (SELECT min(n) FROM newest, unnest(newest.floors) WITH ORDINALITY AS f(floor, n)
                    WHERE 1 - (c.embedding <=> newest.direction) < floor)
            FROM items i
            LEFT JOIN sources s ON s.id = i.source_id
            LEFT JOIN chunks c ON c.item_id = i.id AND c.ord = 0
                              AND c.embed_model = %(model)s AND c.embedding IS NOT NULL
            WHERE i.id = %(id)s AND {wall or "true"}
            """,  # noqa: S608 — constant fragments; every value is bound
            {**values, "id": item_id, "model": settings.kb_embed_model, "young": YOUNG},
        ).fetchone()
    if row is None:
        raise NotFound(f"note {item_id} does not exist")
    status, trust, said, vector, old, percent = row
    if status != "active":
        return Place(None, f"it is {status}")
    if said:
        return Place(None, "it is an answer of the owner")
    if trust != "unverified":
        return Place(None, "it is confirmed")
    if not vector:
        return Place(None, f"it has no vector of {settings.kb_embed_model}")
    return Place(percent, "" if old or percent is None else f"it is not {YOUNG.days} days old yet")
