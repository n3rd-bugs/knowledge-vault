"""kbcore.review_trust_guard — evidence never retires what a person confirmed for machine text,
nor what the owner brought back.

The nightly evidence pass weighs the NEIGHBOURS of a contradiction pair, never the pair
itself, so four unverified extractions are enough to outvote an older verified decision.
When the item to retire is verified and the one to keep is not, the row is held for the
owner instead (``kb review apply`` / ``supersede`` / ``dismiss``). A verified item may still
lose to another verified one. An item that the owner brought back after something had taken it
out waits for them as well, whatever stands against it: their veto is on the one pair that took
it out, and the item can stand in others.

The hold is sticky, like the judge's (:func:`kbcore.review_recency.hold_in_force`): the pair
is not judged again every night. It ends when the owner decides the pair, or, for a verified
item, when they confirm the item to keep (:func:`release`). The guard needs no judge, so it is
asked before the precision gate, and once more after it.
"""

from __future__ import annotations

import logging

from kbcore.db import connect, transaction
from kbcore.review_recency import (
    HOLD_KEY,
    HOLD_VERIFIED,
    Outcome,
    hold_reason,
    newer_gap_days,
    stamp_hold,
    would_hold,
)
from kbcore.triage_sql import sql_brought_back

logger = logging.getLogger("kbcore.review_trust_guard")

HOLD_REASON = "held: would retire a verified item for an unverified one - owner decision"
HOLD_BACK = "held: would retire an item that the owner brought back - owner decision"


def objection(keep: int, retire: int) -> str | None:
    """Why only the owner may retire ``retire`` for ``keep``: they brought it back, or it is
    verified and ``keep`` is not. An item without a source counts as verified, as everywhere
    (``COALESCE``); a missing one is left to the caller."""
    with connect() as conn:
        rows = conn.execute(
            f"SELECT i.id, COALESCE(s.trust, 'verified') = 'verified', {sql_brought_back()} "  # noqa: S608
            "FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE i.id = ANY(%s)",
            ([keep, retire],),
        ).fetchall()
    verified = {item: trusted for item, trusted, _back in rows}
    if any(back for item, _trusted, back in rows if item == retire):
        return HOLD_BACK
    return HOLD_REASON if verified.get(retire, False) and not verified.get(keep, True) else None


def check(queue_id: int, keep: int, retire: int) -> Outcome | None:
    """None lets the pair pass. Otherwise the row is held (still open) and nothing retired."""
    if (reason := objection(keep, retire)) is None:
        return None
    probe = {"kind": HOLD_VERIFIED, "keep": keep, "retire": retire}
    if not stamp_hold(queue_id, probe, {"reason": reason}):
        return Outcome(None, None)
    logger.info("contradiction row %s held: %s", queue_id, reason)
    return Outcome(None, HOLD_VERIFIED)


def release() -> int:
    """Lift the holds whose item to keep was verified meanwhile: their reason is gone, so the
    pair is looked at again. Returns how many."""
    with transaction() as conn:
        rows = conn.execute(
            """
            UPDATE review_queue rq SET detail = rq.detail - %(key)s
            FROM items k LEFT JOIN sources s ON s.id = k.source_id
            WHERE rq.resolved = false AND rq.detail->%(key)s->>'kind' = %(kind)s
              AND rq.detail->%(key)s->>'reason' = %(reason)s
              AND k.id = (rq.detail->%(key)s->>'keep')::bigint
              AND COALESCE(s.trust, 'verified') = 'verified'
            RETURNING rq.id, k.id
            """,
            {"key": HOLD_KEY, "kind": HOLD_VERIFIED, "reason": HOLD_REASON},
        ).fetchall()
    for queue_id, keep in rows:
        logger.info("contradiction row %s: item %s is verified now, hold lifted", queue_id, keep)
    return len(rows)


def waits_for_owner(keep: int, retire: int) -> str | None:
    """Why the next night would hold this suggestion instead of carrying it out: the reason
    of the recency guard or of this one, None when neither objects."""
    gap = newer_gap_days(keep, retire)
    if gap is not None and would_hold(gap):
        return hold_reason(gap)
    return objection(keep, retire)
