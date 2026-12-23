"""kbcore.review_trust_guard — evidence never retires what a person confirmed for machine text.

The nightly evidence pass weighs the NEIGHBOURS of a contradiction pair, never the pair
itself, so four unverified extractions are enough to outvote an older verified decision.
When the item to retire is verified and the one to keep is not, the row is held for the
owner instead (``kb review apply`` / ``supersede`` / ``dismiss``). A verified item may still
lose to another verified one.

The hold is sticky, like the judge's (:func:`kbcore.review_recency.hold_in_force`): the pair
is not judged again every night. It ends when the owner decides the pair, or confirms the item
to keep (:func:`release`). The guard needs no judge, so it is asked before the precision gate,
and once more after it.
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

logger = logging.getLogger("kbcore.review_trust_guard")

HOLD_REASON = "held: would retire a verified item for an unverified one - owner decision"


def overrules(keep: int, retire: int) -> bool:
    """``retire`` is verified and ``keep`` is not. An item without a source counts as
    verified, as everywhere (``COALESCE``); a missing one is left to the caller."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT i.id, COALESCE(s.trust, 'verified') = 'verified' "
            "FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE i.id = ANY(%s)",
            ([keep, retire],),
        ).fetchall()
    verified = dict(rows)
    return verified.get(retire, False) and not verified.get(keep, True)


def check(queue_id: int, keep: int, retire: int) -> Outcome | None:
    """None lets the pair pass. Otherwise the row is held (still open) and nothing retired."""
    if not overrules(keep, retire):
        return None
    probe = {"kind": HOLD_VERIFIED, "keep": keep, "retire": retire}
    if not stamp_hold(queue_id, probe, {"reason": HOLD_REASON}):
        return Outcome(None, None)
    logger.info("contradiction row %s held: %s", queue_id, HOLD_REASON)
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
              AND k.id = (rq.detail->%(key)s->>'keep')::bigint
              AND COALESCE(s.trust, 'verified') = 'verified'
            RETURNING rq.id, k.id
            """,
            {"key": HOLD_KEY, "kind": HOLD_VERIFIED},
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
    return HOLD_REASON if overrules(keep, retire) else None
