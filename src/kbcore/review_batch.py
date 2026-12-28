"""kbcore.review_batch — machine notes for a strong model to judge, a batch at a time (§7.4).

The nightly automation leaves every note alone that somebody was shown lately, so what the
sessions see most waits for the owner. When they have tokens left, they let Claude Code or
Codex judge a batch: this module chooses the notes, the most shown first, and
:mod:`kbcore.review_batch_text` writes them down. The KB calls no such model itself.

A batch changes no note. Each of its rows carries ``review_queue.detail.batches.<code>`` =
``{n, near, shown, places, at, reader}``, and later the verdict (:mod:`kbcore.review_verdicts`).
That stands in the database because the MCP containers do not see the folder of the command line.

One row in ten is closed already and has a known answer (``expect`` and ``judge`` in its stamp).
Nothing in the text tells these rows apart: they show whether the reader judges well, and they
catch an answer whose numbers slipped. Two good readers differ on one in four of the notes that
one of them kept, and one that reads nothing throws out three in four.
"""

from __future__ import annotations

import secrets
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from itertools import chain
from typing import Any, NamedTuple

import psycopg
from psycopg.types.json import Jsonb

from kbcore import review_batch_text as text_of
from kbcore import scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.ensemble_retrospective import OWNER_VERDICT
from kbcore.errors import InvalidOperation
from kbcore.review_apply_rails import contested_items, plan_run
from kbcore.review_batch_text import Questions
from kbcore.review_triage import APPLIED_NOTE
from kbcore.triage_sql import (
    sql_batch_reserved,
    sql_judge_doubted,
    sql_triage_field,
    sql_verdict_applied,
    sql_worth_a_yes,
)

#: Who reads the text. Claude may see every project, Codex those of KB_REVIEW_CODEX_PROJECTS.
READERS = CLAUDE, CODEX = "claude", "codex"

#: The tools in access_log that put a note before a reader. Left out: a note that somebody
#: opened by its number, a copy that search folded away, and what a guest wrote.
PLACES = ("mcp.kb_search", "rest.search", "rest.recall", "web.search", "cli.search", "deepsearch")
WINDOW = timedelta(days=30)
#: A batch without an answer is handed out again, but not while another session may read it.
AT_WORK = timedelta(hours=1)
#: So old may a batch be when its answer comes; the command line keeps the text as long.
LIFETIME = timedelta(days=7)

ORDERS = {
    "shown": f"COALESCE(seen.times, 0) DESC, {sql_judge_doubted()} DESC, rq.id DESC",
    "newest": "rq.id DESC",
    "oldest": "rq.id",
}
KNOWN_ONE_IN, KNOWN_MAX = 10, 20
#: Whose decision a known answer is, the surest first: the owner's, a strong model's in an earlier
#: batch, the local model's.
JUDGES = PERSON, BATCH, MODEL = "person", "batch", "model"
#: How a reader did on the rows with a known answer: by whose decision it is and what it says
#: ("keep" or "gone"), how many verdicts agree, of how many.
Known = dict[tuple[str, str], tuple[int, int]]
#: Of older notes nobody knows the answer: most that a person had confirmed five months ago told
#: the state of a day that is over, and every good reader threw them out.
KNOWN_YOUNG = timedelta(days=90)

SEEN = """
    SELECT item_id, count(*) AS times FROM access_log
    WHERE ts > %(since)s AND ts <= %(until)s AND tool = ANY(%(places)s) GROUP BY item_id"""


class Waiting(NamedTuple):
    """An open row that a batch may take."""

    qid: int
    item_id: int
    project: str
    shown: int  # how many places the note took in the last 30 days


class Batch(NamedTuple):
    code: str
    text: str
    rows: int
    shown: int  # the places that its open rows took in the last 30 days
    places: int  # and those of all notes together


def window(until: datetime) -> dict[str, Any]:
    """The named values of :data:`SEEN`: the 30 days before ``until``."""
    return {"since": until - WINDOW, "until": until, "places": list(PLACES)}


def places(until: datetime) -> int:
    """How many places notes took in results and prompts in the 30 days before ``until``."""
    with connect() as conn:
        return conn.execute(
            f"SELECT COALESCE(sum(times), 0)::bigint FROM ({SEEN}) seen",  # noqa: S608
            window(until),
        ).fetchone()[0]


def open_batch(
    n: int | None = None,
    project: str | None = None,
    order: str = "shown",
    reader: str = CLAUDE,
    *,
    shown_only: bool = False,
) -> Batch | None:
    """Choose at most ``n`` notes, write the text for ``reader`` and stamp their rows with its
    code. None when there is nothing to judge. ``shown_only`` leaves out what no session was
    shown in the last 30 days."""
    projects, most = asked_for(project, reader), settings.kb_review_batch_max
    size = most if n is None else min(n, most)
    if size < 1:
        raise InvalidOperation("a batch needs at least one note")
    questions = text_of.private_questions()
    known = min(KNOWN_MAX, size // KNOWN_ONE_IN)
    with transaction() as conn:
        one_at_a_time(conn)
        picked = _pick(size - known, projects, order, questions, shown_only)
        if not picked:
            return None
        known = min(known, -(-len(picked) // (KNOWN_ONE_IN - 1)))  # a short batch gets fewer
        rows = {row.qid: row.item_id for row in picked}
        stamps: dict[int, dict[str, Any]] = {row.qid: {"shown": row.shown} for row in picked}
        here = {row.project for row in picked}
        for qid, item_id, stamp in _known(known, projects, here, questions):
            rows[qid], stamps[qid] = item_id, stamp
        code, now = new_code(conn), datetime.now(UTC)
        text, shown = text_of.write(code, rows, questions)
        common = {"at": now.isoformat(), "reader": reader, "places": places(now)}
        stamp_rows(conn, code, {qid: {**stamps[qid], **shown[qid], **common} for qid in rows})
    return Batch(code, text, len(rows), sum(row.shown for row in picked), common["places"])


def one_at_a_time(conn: psycopg.Connection) -> None:
    """Two sessions that ask at the same moment must not get the same rows: the second one waits
    here until the first has stamped its own. This mode stops nobody else: neither who reads the
    queue nor who writes to it."""
    conn.execute("LOCK TABLE review_queue IN SHARE UPDATE EXCLUSIVE MODE")


def new_code(conn: psycopg.Connection) -> str:
    """A code that no row carries yet."""
    taken = "SELECT 1 FROM review_queue WHERE detail->'batches' ? %s LIMIT 1"
    code = secrets.token_hex(3)
    while conn.execute(taken, (code,)).fetchone():
        code = secrets.token_hex(3)
    return code


# --- who may see what ----------------------------------------------------------


def asked_for(project: str | None, reader: str) -> list[str] | None:
    """The projects of a batch for ``reader``: the one that was asked for, or all that the
    reader may see (None: every one)."""
    projects = may_see(reader)
    if project and projects and project not in projects:
        raise InvalidOperation(
            f"Codex may not see the project {project}, only {', '.join(projects)} "
            "(KB_REVIEW_CODEX_PROJECTS)"
        )
    return [project] if project else projects


def may_see(reader: str) -> list[str] | None:
    """The projects whose notes ``reader`` may be shown now; None: all of them. Refuses everybody
    but the owner, and all of it while batches are switched off."""
    scope.require_owner("a review batch")
    if settings.kb_review_batch_max <= 0:
        raise InvalidOperation("review batches are switched off (KB_REVIEW_BATCH_MAX=0)")
    if reader not in READERS:
        raise InvalidOperation(f"the reader is one of {', '.join(READERS)}, not {reader!r}")
    if reader == CLAUDE:
        return None
    if settings.review_codex_projects == []:
        raise InvalidOperation(
            "Codex may see no project yet: the owner names them in KB_REVIEW_CODEX_PROJECTS"
        )
    return settings.review_codex_projects


def visible(projects: list[str] | None) -> tuple[str, dict[str, Any]]:
    """The condition that item ``i`` is of one of these projects (None: all), and its values. A
    server for public projects only (KB_PUBLIC_ONLY) keeps the others even from its owner."""
    wall, values = scope.project_predicate_named("i.project")
    named = "(%(projects)s::text[] IS NULL OR i.project = ANY(%(projects)s))"
    return f"({named} AND {wall or 'true'})", {**values, "projects": projects}


# --- which rows ----------------------------------------------------------------


def waiting(
    projects: list[str] | None = None, order: str = "shown", *, until: datetime | None = None
) -> list[Waiting]:
    """The open rows that a batch may take, in ``order``. Left out are the sides of an open
    contradiction (two texts do not settle it), rows that the nightly automation closes by
    itself, those that wait for the owner's yes, and the rows of every batch that was handed out
    in the last 24 hours."""
    if order not in ORDERS:
        raise InvalidOperation(f"the order is one of {', '.join(ORDERS)}, not {order!r}")
    now = until or datetime.now(UTC)
    allowed, values = visible(projects)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT rq.id, i.id, i.project, COALESCE(seen.times, 0)
            FROM review_queue rq
            JOIN items i ON i.id = rq.item_id
            LEFT JOIN sources s ON s.id = i.source_id
            LEFT JOIN ({SEEN}) seen ON seen.item_id = i.id
            WHERE rq.resolved = false AND rq.reason = 'unverified_extraction'
              AND i.status = 'active' AND COALESCE(s.trust, 'verified') = 'unverified'
              AND {allowed} AND NOT {sql_worth_a_yes()}
              AND NOT {sql_batch_reserved()}
            ORDER BY {ORDERS[order]}
            """,  # noqa: S608 — constant fragments; every value is bound
            {**window(now), **values},
        ).fetchall()
    at_night, contested = _closed_at_night(), contested_items()
    found = (Waiting(*row) for row in rows)
    return [r for r in found if r.qid not in at_night and r.item_id not in contested]


def _closed_at_night() -> set[int]:
    """The rows whose stored verdict the nightly automation carries out without anybody's help,
    now or when they have waited long enough."""
    if not settings.kb_auto_apply_enabled:
        return set()
    night = plan_run(0, Counter())
    return {r.qid for r in chain(night.eligible, night.cluster_winners, night.dead_dup_targets)}


def _pick(
    n: int, projects: list[str] | None, order: str, questions: Questions, shown_only: bool
) -> list[Waiting]:
    """The first ``n`` waiting rows whose note may leave the KB, one row for each note."""
    picked: dict[int, Waiting] = {}
    rows = [row for row in waiting(projects, order) if row.shown or not shown_only]
    for start in range(0, len(rows), n):
        for row in _may_leave(rows[start : start + n], questions):
            picked.setdefault(row.item_id, row)
        if len(picked) >= n:
            break
    return list(picked.values())[:n]


def _may_leave(rows: list[Waiting], questions: Questions) -> list[Waiting]:
    notes = text_of.notes([row.item_id for row in rows])
    return [r for r in rows if not text_of.quotes_the_test(notes[r.item_id], questions)]


def shown_waiting(
    projects: list[str] | None = None, *, until: datetime | None = None
) -> list[Waiting]:
    """What a triage would get now: the notes that a session was shown in the last 30 days and
    that a batch may hold, one row for each note."""
    rows = [row for row in waiting(projects, until=until) if row.shown]
    found = {row.item_id: row for row in _may_leave(rows, text_of.private_questions())}
    return list(found.values())


# --- rows with a known answer --------------------------------------------------


def _known(
    n: int, projects: list[str] | None, here: set[str], questions: Questions
) -> list[tuple[int, int, dict[str, str]]]:
    """At most ``n`` closed rows as (queue id, item id, stamp), one for each note, two of three
    kept and the others thrown out. What a person decided comes first, then what a strong model
    did in an earlier batch that stands, then the verdicts of the local model, and those of the
    projects in ``here`` before others."""
    if n < 1:
        return []
    allowed, values = visible(projects)
    earlier = "rq.detail->'batches'->(rq.detail->'auto_resolution'->>'batch')->>'verdict'"
    with connect() as conn:
        rows = conn.execute(
            f"""
            WITH closed AS (
              SELECT rq.id AS qid, i.id AS item_id, i.project, {OWNER_VERDICT} AS person,
                     CASE WHEN rq.detail->'auto_resolution' ? 'undone_at' THEN NULL
                          WHEN i.status = 'active' AND {earlier} = 'keep' THEN 'keep'
                          WHEN i.status = 'archived' AND {earlier} IN ('noise', 'wrong', 'old')
                            THEN 'reject'
                     END AS batch,
                     CASE WHEN {earlier} IS NOT NULL THEN NULL
                          WHEN i.status = 'active' AND {sql_triage_field("action")} = 'keep'
                            THEN 'keep'
                          WHEN i.status = 'archived' AND {sql_verdict_applied()} THEN 'reject'
                     END AS model, i.status
              FROM review_queue rq
              JOIN (SELECT i.*, s.trust, COALESCE(i.meta, '{{}}'::jsonb) ? 'repair' AS repaired
                    FROM items i LEFT JOIN sources s ON s.id = i.source_id) i ON i.id = rq.item_id
              WHERE rq.resolved AND rq.reason = 'unverified_extraction' AND i.meta ? 'quote'
                AND i.created_at > %(young)s AND {allowed}
            ), judged AS (
              SELECT DISTINCT ON (item_id) qid, item_id, project,
                     COALESCE(person, batch, model) AS verdict,
                     CASE WHEN person IS NOT NULL THEN 1 WHEN batch IS NOT NULL THEN 2 ELSE 3
                     END AS judge
              FROM closed
              WHERE COALESCE(person, batch, model) = 'reject'
                 OR (COALESCE(person, batch, model) = 'keep' AND status = 'active')
              ORDER BY item_id, judge, qid DESC
            )
            SELECT qid, item_id, verdict, judge FROM (
              SELECT *, row_number() OVER (PARTITION BY verdict
                ORDER BY judge, project = ANY(%(here)s) DESC, random()) AS place
              FROM judged) ranked
            WHERE place <= %(look)s ORDER BY verdict, place
            """,  # noqa: S608 — constant fragments; every value is bound
            {
                **values,
                "here": sorted(here),
                "applied": APPLIED_NOTE,
                "young": datetime.now(UTC) - KNOWN_YOUNG,
                "look": 3 * n,  # some are left out below, because they quote the test
            },
        ).fetchall()
    notes = text_of.notes([r[1] for r in rows])
    found: dict[str, list[tuple[int, int, dict[str, str]]]] = {"keep": [], "reject": []}
    for qid, item_id, verdict, judge in rows:
        if not text_of.quotes_the_test(notes[item_id], questions):
            stamp = {
                "expect": "keep" if verdict == "keep" else "gone",
                "judge": JUDGES[judge - 1],
            }
            found[verdict].append((qid, item_id, stamp))
    return found["keep"][: n - n // 3] + found["reject"][: n // 3]


# --- the stamps, and going on another day --------------------------------------


def stamp_rows(conn: psycopg.Connection, code: str, stamps: dict[int, dict[str, Any]]) -> None:
    """Merge each stamp into its row's ``detail.batches.<code>``; the rest of a detail stays."""
    conn.execute(
        """
        UPDATE review_queue rq
        SET detail = COALESCE(rq.detail, '{}'::jsonb) || jsonb_build_object('batches',
              COALESCE(rq.detail->'batches', '{}'::jsonb) || jsonb_build_object(%(code)s::text,
                COALESCE(rq.detail->'batches'->%(code)s::text, '{}'::jsonb) || m.stamp))
        FROM jsonb_each(%(stamps)s) AS m(qid, stamp)
        WHERE rq.id = m.qid::bigint
        """,
        {"code": code, "stamps": Jsonb({str(qid): stamp for qid, stamp in stamps.items()})},
    )


def unfinished(
    reader: str, *, young: bool = False, project: str | None = None, pairs: bool = False
) -> dict[str, bool]:
    """The batches of ``reader`` that nobody finished or took back, the oldest first, and whether
    the text is worth reading again: it is while no verdict is stored and most of its rows are
    open. Left out is one with a note that ``reader`` may no longer see and, unless ``young``,
    one that was handed out within the last hour, because a session may be at work. With a
    ``project`` only batches that ask about nothing else; a known answer may be from elsewhere.
    ``pairs``: also those of conflicting notes (:mod:`kbcore.review_pairs`)."""
    allowed, values = visible(may_see(reader))
    now = datetime.now(UTC)
    age = {"oldest": now - LIFETIME, "newest": now if young else now - AT_WORK}
    asked = {"reader": reader, "only": project, "pairs": pairs}
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT b.key, NOT bool_or(b.value ? 'verdict')
                     AND 2 * count(*) FILTER (WHERE NOT rq.resolved)
                         > count(*) FILTER (WHERE NOT b.value ? 'expect')
            FROM review_queue rq
            JOIN items i ON i.id = rq.item_id
            CROSS JOIN jsonb_each(rq.detail->'batches') b
            WHERE b.value->>'reader' = %(reader)s
            GROUP BY b.key
            HAVING bool_and({allowed}) AND NOT bool_or(b.value ? 'done')
               AND (%(pairs)s OR NOT bool_or(b.value ? 'pair'))
               AND NOT bool_or(COALESCE(rq.detail->'auto_resolution' ? 'undone_at'
                                 AND rq.detail->'auto_resolution'->>'batch' = b.key, false))
               AND max((b.value->>'at')::timestamptz) BETWEEN %(oldest)s AND %(newest)s
               AND (%(only)s::text IS NULL OR bool_and(b.value ? 'expect' OR i.project = %(only)s))
            ORDER BY max(b.value->>'at')
            """,  # noqa: S608 — a constant fragment; every value is bound
            {**values, **age, **asked},
        ).fetchall()
    return dict(rows)


def carried_out(codes: Iterable[str]) -> set[str]:
    """Those of these batches that were carried out to their end."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT b.key FROM review_queue rq, jsonb_each(rq.detail->'batches') b "
            "WHERE b.key = ANY(%s) AND b.value ? 'done'",
            (list(codes),),
        ).fetchall()
    return {row[0] for row in rows}


def last_done() -> datetime | None:
    """When a batch was carried out for the last time; None: never."""
    with connect() as conn:
        return conn.execute(
            "SELECT max((b.value->>'done')::timestamptz) "
            "FROM review_queue rq, jsonb_each(rq.detail->'batches') b"
        ).fetchone()[0]


def hand_out_again(code: str) -> None:
    """From now on the batch keeps its rows for another day."""
    scope.require_owner("a review batch")
    with transaction() as conn:
        qids = conn.execute(
            "SELECT id FROM review_queue WHERE detail->'batches' ? %s", (code,)
        ).fetchall()
        at = datetime.now(UTC).isoformat()
        stamp_rows(conn, code, {qid: {"at": at} for (qid,) in qids})
