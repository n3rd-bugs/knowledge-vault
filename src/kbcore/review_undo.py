"""kbcore.review_undo — taking applied reject verdicts back.

Split from :mod:`kbcore.review_apply` (300-line ratchet), which re-exports both names.
"""

from __future__ import annotations

from datetime import UTC, datetime

from psycopg.types.json import Jsonb

from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation
from kbcore.review_apply_rails import APPLIED_STATUS, STAMP_KIND
from kbcore.review_apply_rows import KEPT_STAMP_KIND, WINNER_STAMP_KIND
from kbcore.review_moot import reopen_unmooted_in
from kbcore.triage_sql import TRIAGE_KEY_SQL, sql_triage_field, sql_verdict_applied

#: Stamp kinds :func:`undo_auto_applied` can reverse: the effects of the auto-apply, of the
#: owner's bulk run and of a batch of ``kb review verdicts``. A row carrying any other kind (a
#: human's dismissal, a quiet expiry, a terminal triage_unresolvable stamp) is never touched by
#: the undo.
UNDOABLE_KINDS = (STAMP_KIND, WINNER_STAMP_KIND, KEPT_STAMP_KIND)


def undo_auto_applied(
    since: datetime | None = None, *, batch: str | None = None, dry_run: bool = False
) -> list[int]:
    """Reverse applied rejects AND cluster-winner closes: all those stamped at/after
    ``since``, or exactly those of one run, by the ``batch`` in their stamps.

    NEVER scheduled: this is the escape hatch for an owner who disagrees with a
    batch. Per row (its own transaction) it flips the item back to ``active`` —
    but ONLY from the exact status this automation left it in, so a later human
    supersede/archive is never undone — reopens the review row, and annotates the
    stamp with ``undone_at``. That annotation is also the VETO:
    ``review_apply_rails.candidates`` permanently excludes an undone row, so
    tonight's run cannot silently re-apply what the owner just reversed. That is why
    one run can be named: ``since`` takes back every later nightly as well.

    A CLUSTER-WINNER CLOSE (:data:`kbcore.review_apply_rows.WINNER_STAMP_KIND`) is
    reversed by the SAME selector, because everything the CLI, DATA_FLOW and the
    KB record say about auto-apply being reversible has to be true of every effect
    it has. That row carries no ``action``, so ``APPLIED_STATUS`` yields nothing
    and no item is touched — correctly, since closing a winner never touched one.
    Its ``undone_at`` is the same permanent veto against re-closing it. A row that a batch
    closed as kept (:data:`kbcore.review_apply_rows.KEPT_STAMP_KIND`) is the same case. The
    notes that such a batch left open as worth the owner's yes lose that mark, and the verdict
    of its judge with it, so the local model is asked about them again.

    An OPEN row counts only if its item is already in the state its stamp names: a run
    that was cut off between the two. A stamped row whose item is active changed nothing.
    The ``derived_from`` relation a duplicate marking added is left in place — automation
    never deletes rows (Invariant 5); it is an audit trail, and re-marking is
    ``ON CONFLICT DO NOTHING``.

    Returns the reversed queue ids (``dry_run`` returns what WOULD be reversed
    and writes nothing).
    """
    if (since is None) == (batch is None):
        raise InvalidOperation("undo_auto_applied takes a time or a batch, one of the two")
    if since is not None and since.tzinfo is None:
        raise InvalidOperation("undo_auto_applied requires a timezone-aware UTC datetime")
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT rq.id, rq.item_id, rq.detail->'auto_resolution'
            FROM review_queue rq LEFT JOIN items i ON i.id = rq.item_id
            WHERE rq.detail->'auto_resolution'->>'kind' = ANY(%(kinds)s)
              AND rq.detail->'auto_resolution'->>'undone_at' IS NULL
              AND (rq.resolved OR {sql_verdict_applied()})
              AND (%(batch)s::text IS NULL OR rq.detail->'auto_resolution'->>'batch' = %(batch)s)
              AND (%(since)s::timestamptz IS NULL
                   OR (rq.detail->'auto_resolution'->>'at')::timestamptz >= %(since)s)
            ORDER BY rq.id
            """,  # noqa: S608 — constant fragment; every value is bound
            {"kinds": list(UNDOABLE_KINDS), "since": since, "batch": batch},
        ).fetchall()
    if dry_run:
        return [int(r[0]) for r in rows]
    at = datetime.now(UTC).isoformat()
    undone: list[int] = []
    for qid, item_id, res in rows:
        prior = res if isinstance(res, dict) else {}
        expected = APPLIED_STATUS.get(str(prior.get("action")))
        with transaction() as conn:
            if expected is not None:
                # The note itself says that the owner brought it back, as after `kb archive --undo`:
                # the stamp of its row is lost when the row is closed another time.
                back = Jsonb({"unarchived": {"at": at, "was": prior}})
                conn.execute(
                    "UPDATE items SET status = 'active', updated_at = now(), "
                    "meta = COALESCE(meta, '{}'::jsonb) || %s WHERE id = %s AND status = %s",
                    (back, item_id, expected),
                )
                reopen_unmooted_in(conn, [item_id])  # its swept contradiction rows too
            conn.execute(
                "UPDATE review_queue SET resolved = false, "
                "detail = COALESCE(detail, '{}'::jsonb) || %s WHERE id = %s",
                (Jsonb({"auto_resolution": {**prior, "undone_at": at}}), qid),
            )
        undone.append(int(qid))
    with transaction() as conn:  # what the judge of a batch found worth a yes
        conn.execute(
            "UPDATE review_queue SET detail = detail - 'confirm' - CASE "
            f"WHEN {sql_triage_field('batch', 'detail')} = detail->'confirm'->>'batch' "
            f"THEN {TRIAGE_KEY_SQL} ELSE '' END "
            "WHERE detail->'confirm'->>'batch' = %(batch)s "
            "OR (detail->'confirm'->>'at')::timestamptz >= %(since)s",
            {"batch": batch, "since": since},
        )
    return undone
