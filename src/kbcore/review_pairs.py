"""kbcore.review_pairs — two notes that contradict each other, for a strong model to judge (§7.4).

The nightly pass finds such pairs and weighs what else the KB says about them. It settles one only
when that was clear for several nights and neither a newer nor a confirmed note would go
(:mod:`kbcore.review_recency`). The others waited for a session that knows the project, and few
sessions took one up: 379 were open at the end of December 2026. So a triage hands them out as
well, in batches of their own, and carries out the verdicts after the same yes of the owner.

==========  ============================================================================
``a``       note a holds, and b goes: it is superseded by a. ``b`` is the other way round
``both``    no conflict: the row closes and both notes stay
``unsure``  the pair stays open
==========  ============================================================================

A pair has the stamp of a note, ``detail.batches.<code>``, and its two notes in it as ``pair``. So
:mod:`kbcore.review_batch` and :mod:`kbcore.review_answer` treat its batch like any other. But a
note can stand in many pairs, so all pairs of a go are planned and carried out together
(:mod:`kbcore.review_pairs_plan`, :func:`apply`).

``kb review undo-auto --batch CODE`` takes a batch back (:func:`take_back`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from psycopg.types.json import Jsonb

from kbcore import (
    consolidation,
    review_batch,
    review_moot,
    review_pairs_text,
    review_restore,
    scope,
)
from kbcore import review_batch_text as text_of
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.review_apply_rows import close_kept
from kbcore.review_pairs_plan import Going, Plan, in_order
from kbcore.review_pairs_text import Pair
from kbcore.supersede import supersede
from kbcore.triage_sql import sql_batch_reserved, sql_triage_field

#: Pairs in one batch. With the notes beside them they are about as much text as 200 notes.
SIZE = 50
#: The stamp of a row that a batch settled (``detail.auto_resolution.kind``).
KIND = review_restore.BATCH_KIND
#: How the reason of a note begins that went this way.
BACK = f"{review_restore.BATCH_REASON} "


# --- handing them out ----------------------------------------------------------


def waiting(projects: list[str] | None = None) -> list[Pair]:
    """The open pairs that a batch may take, those first whose notes were shown most. Left out are

    - those of the last day's batches, and those that a reader judged in the last three months:
      the same texts give the same answer;
    - those with a note that the owner brought back from such a batch: they know better;
    - two documents of a repository, because git has both and nobody can take one out here.

    The same two notes can stand in two rows, one for each direction. The older one counts."""
    allowed, values = review_batch.visible(projects)
    with connect() as conn:
        rows = conn.execute(
            f"""
            WITH seen AS ({review_batch.SEEN}),
            asked AS (
              SELECT *, row_number() OVER (PARTITION BY LEAST(x, y), GREATEST(x, y)
                                           ORDER BY id) AS nr
              FROM (SELECT *, (detail->>'a_id')::bigint AS x, (detail->>'b_id')::bigint AS y
                    FROM review_queue
                    WHERE NOT resolved AND reason = 'contradiction') found)
            SELECT rq.id, a.id, b.id,
                   COALESCE((SELECT times FROM seen WHERE item_id = a.id), 0)::int,
                   COALESCE((SELECT times FROM seen WHERE item_id = b.id), 0)::int,
                   ARRAY(SELECT o.id
                         FROM jsonb_array_elements(COALESCE(rq.detail->'evidence', '[]'))
                              WITH ORDINALITY e(found, place)
                         JOIN items o ON o.id = (e.found->>'item_id')::bigint
                         WHERE o.project IN (a.project, b.project) AND o.status = 'active'
                           AND o.type NOT IN ('summary', 'report') AND o.id NOT IN (a.id, b.id)
                         ORDER BY e.place)
            FROM asked rq
            JOIN items a ON a.id = rq.x AND a.status = 'active'
            JOIN items b ON b.id = rq.y AND b.status = 'active'
            WHERE rq.nr = 1
              AND NOT EXISTS (
                SELECT 1 FROM items i WHERE i.id IN (a.id, b.id) AND (NOT {allowed}
                  OR jsonb_path_exists(COALESCE(i.meta, '{{}}'::jsonb),
                       '$.restored[*].supersede_reason ? (@ starts with "{BACK}")')))
              AND NOT EXISTS (
                SELECT 1 FROM jsonb_each(rq.detail->'batches') t WHERE t.value ? 'verdict'
                  AND (t.value->>'at')::timestamptz > now() - interval '90 days')
              AND 2 > (SELECT count(*) FROM sources s
                       WHERE s.id IN (a.source_id, b.source_id) AND s.kind = 'git')
              AND NOT {sql_batch_reserved()}
              AND NOT COALESCE(rq.detail->'auto_resolution'->>'kind' = %(kind)s, false)
            """,  # noqa: S608 — constant fragments; every value is bound
            {**review_batch.window(datetime.now(UTC)), **values, "kind": KIND},
        ).fetchall()
    return sorted((Pair(*row) for row in rows), key=lambda p: (-p.a_shown - p.b_shown, -p.qid))


def ready(projects: list[str] | None = None) -> list[Pair]:
    """What a triage would get now: the waiting pairs whose two notes may leave the KB."""
    return _may_leave(waiting(projects), text_of.private_questions())


def _may_leave(pairs: list[Pair], questions: text_of.Questions) -> list[Pair]:
    notes = text_of.notes(sorted({item for pair in pairs for item in (pair.a, pair.b)}))
    here = {item for item, note in notes.items() if text_of.quotes_the_test(note, questions)}
    return [pair for pair in pairs if not here & {pair.a, pair.b}]


def open_batch(
    project: str | None = None, reader: str = review_batch.CLAUDE
) -> review_batch.Batch | None:
    """Choose the next pairs, write the text for ``reader`` and stamp their rows, as
    :func:`kbcore.review_batch.open_batch` does with notes. None when none waits."""
    projects = review_batch.asked_for(project, reader)
    questions = text_of.private_questions()
    size = min(SIZE, settings.kb_review_batch_max)
    with transaction() as conn:
        review_batch.one_at_a_time(conn)
        picked = _may_leave(waiting(projects), questions)[:size]
        if not picked:
            return None
        code, now = review_batch.new_code(conn), datetime.now(UTC)
        text, asked = review_pairs_text.write(code, picked, questions)
        places = review_batch.places(now)
        common = {"at": now.isoformat(), "reader": reader, "places": places}
        shown = {p.qid: p.a_shown + p.b_shown for p in picked}
        stamps = {
            p.qid: {
                "pair": [p.a, p.b],
                "times": [p.a_shown, p.b_shown],
                "shown": shown[p.qid],
                **asked[p.qid],
                **common,
            }
            for p in picked
        }
        review_batch.stamp_rows(conn, code, stamps)
    return review_batch.Batch(code, text, len(picked), sum(shown.values()), places)


def draw(reader: str, project: str | None = None) -> Iterator[review_batch.Batch]:
    """Batches until every open pair is in one."""
    while batch := open_batch(project, reader):
        yield batch


# --- doing it, and taking it back ----------------------------------------------


def apply(plans: list[Plan]) -> int:
    """Carry out all plans of a go; returns how many pairs somebody else changed at the same time.
    No batch is finished before the last pair is settled: after a cut the same call, with a new
    plan, goes on where it stopped."""
    scope.require_owner("a review batch")
    for todo in plans:
        verdicts = {
            qid: {"verdict": said.word, "why": said.why, "by": todo.by}
            for qid, said in todo.said.items()
        }
        with transaction() as conn:
            review_batch.stamp_rows(conn, todo.code, verdicts)
        _overrule_the_night(todo)
    _ask_on(plans)  # before the first note goes, because a plan made after a cut has forgotten it
    raced = sum(not _settle(todo, going.qid, going) for todo, going in in_order(plans))
    raced += sum(not _settle(todo, qid) for todo in plans for qid in todo.both)
    # The other pairs of the notes that went. The owner has just decided about them, so an older
    # word of theirs against the night keeps none of these open.
    review_moot.close_moot_contradictions({qid for todo in plans for qid in todo.pairs})
    done = {"done": datetime.now(UTC).isoformat()}
    for todo in plans:
        with transaction() as conn:
            review_batch.stamp_rows(conn, todo.code, dict.fromkeys(todo.pairs, done))
    return raced


def _settle(todo: Plan, qid: int, going: Going | None = None) -> bool:
    """Close the rows of a pair and take the note out that goes, all or nothing. False when one of
    the two went a moment ago."""
    by, now = f"batch: {todo.by}", datetime.now(UTC).isoformat()
    stamp: dict[str, Any] = {"kind": KIND, "batch": todo.code, "by": by, "at": now}
    try:
        with transaction() as conn:
            row = conn.execute(
                "SELECT detail->>'a_id', detail->>'b_id' FROM review_queue "
                "WHERE id = %s AND NOT resolved FOR UPDATE",
                (qid,),
            ).fetchone()
            if row is None:
                return False
            if going:
                (endless,) = conn.execute(
                    "SELECT valid_to IS NULL FROM items WHERE id = %s FOR UPDATE", (going.retire,)
                ).fetchone()
                reason = f"{BACK}{todo.code}: {todo.said[qid].why}"
                supersede(going.retire, new_item_id=going.keep, reason=reason, conn=conn)
                stamp |= {"keep": going.keep, "retire": going.retire, "endless": endless}
            conn.execute(
                "UPDATE review_queue SET resolved = true, detail = detail || %(stamp)s "
                "WHERE NOT resolved AND reason = 'contradiction' "
                "AND (detail->>'a_id', detail->>'b_id') IN ((%(a)s, %(b)s), (%(b)s, %(a)s))",
                {"stamp": Jsonb({"auto_resolution": stamp}), "a": row[0], "b": row[1]},
            )
    except (InvalidOperation, NotFound):  # outside, so that nothing of it stays
        return False
    return True


def _overrule_the_night(todo: Plan) -> None:
    """A verdict of the local model can wait to throw out a note that this batch keeps. Only the
    open pair stood in its way, and a stronger reader has just said that the note holds. What the
    local model says later cannot either (:mod:`kbcore.review_apply_rails`, rail 4). The mark of
    the owner on a row (``undone_at``) stops the night as well, and stays."""
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT rq.id FROM review_queue rq
            WHERE rq.item_id = ANY(%s) AND rq.reason = 'unverified_extraction' AND NOT rq.resolved
              AND {sql_triage_field("action")} LIKE 'reject%%'
              AND NOT COALESCE(rq.detail->'auto_resolution' ? 'undone_at', false)
            """,  # noqa: S608 — a constant fragment; the value is bound
            (list(todo.holds),),
        ).fetchall()
    for (qid,) in rows:
        close_kept(qid, todo.code, f"batch: {todo.by}")


def _ask_on(plans: Iterable[Plan]) -> None:
    """A note that stays although its reader doubts it loses its question when the other one of
    the pair goes. So it is asked about beside the note that will be there in the end."""
    for todo in plans:
        for going, _why in todo.doubted:
            if going.keep not in todo.pairs[going.qid]:
                consolidation.record_contradiction(*sorted((going.keep, going.retire)))


def take_back(
    since: datetime | None = None, *, batch: str | None = None, dry_run: bool = False
) -> list[int]:
    """Bring back what batches of pairs took out, and open their pairs again: one ``batch``, or
    all since a time, as :func:`kbcore.review_undo.undo_auto_applied` does for notes. Returns the
    rows. A note that somebody replaced or archived by hand since then stays as it is."""
    scope.require_owner("taking a review batch back")
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT id, detail->'auto_resolution' FROM review_queue
            WHERE resolved AND detail->'auto_resolution'->>'kind' = %(kind)s
              AND (%(batch)s::text IS NULL OR detail->'auto_resolution'->>'batch' = %(batch)s)
              AND (%(since)s::timestamptz IS NULL
                   OR (detail->'auto_resolution'->>'at')::timestamptz >= %(since)s)
            ORDER BY id
            """,
            {"kind": KIND, "batch": batch, "since": since},
        ).fetchall()
    if dry_run:
        return [qid for qid, _stamp in rows]
    back, here = [], set()
    for qid, stamp in rows:
        if "retire" in stamp and stamp["retire"] not in here:
            note = f"batch {stamp['batch']} was taken back"
            try:
                review_restore.restore_auto_resolved(stamp["retire"], apply=True, note=note)
            except InvalidOperation:
                continue
            here.add(stamp["retire"])
        _open_again(qid, stamp)  # both rows, where the same two notes stand in two
        back.append(qid)
    return back


def _open_again(qid: int, stamp: dict[str, Any]) -> None:
    undone = {**stamp, "undone_at": datetime.now(UTC).isoformat()}
    with transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET resolved = false, detail = detail || %s WHERE id = %s",
            (Jsonb({"auto_resolution": undone}), qid),
        )
