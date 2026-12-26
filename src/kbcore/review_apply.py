"""kbcore.review_apply — AUTOMATED application of reject_* triage suggestions.

Owner decision 2026-08-02, REVISING the 2026-07-18 decision that "a human
applies suggestions in bulk". The human apply loop had been dead 15 days while
853 known-bad items — every one reject-suggested by the nightly LLM triage —
sat ACTIVE in retrieval, growing ~290/day, and *permanently exempt from
quiet-expiry* (``review_auto._QUIET_ELIGIBLE`` deliberately never expires a
reject-suggested row, because closing it would leave the item live forever).
The backlog therefore could not drain by any existing path. Automation now
applies those suggestions under machine rails (:mod:`kbcore.review_apply_rails`).

WHAT DOES NOT MOVE (settled, do not re-litigate):

* promotion / trust escalation stays owner-only in kbcore (Invariant 10);
  nothing here ever raises trust — it only retires;
* automation never deletes (Invariant 5) — every effect is a status flip
  (``items.status`` active -> archived/duplicate, ``review_queue.resolved``);
* ``keep`` suggestions are NEVER auto-applied; they expire naturally.

AUTHORITY (why this may run without owner scope at the call site): the nightly
worker invokes it, and a worker has no principal to present. The authority is
not "the caller is the owner" but the SHAPE of the work — a DEMOTION of a row
the machine itself suggested, gated behind machine-checkable rails (a
cooling-off the owner can veto inside, an access exclusion that hands anything
an agent actually read back to the human, target liveness, a re-checked state
guard, and a cap), fully stamped and reversed by :func:`undo_auto_applied`.
Escalation would need owner scope; demotion under these rails does not.

The status transitions are NOT reimplemented here: reject_noise goes through
:func:`kbcore.review.reject` and reject_duplicate through
:func:`kbcore.consolidation.mark_duplicate` + :func:`kbcore.review.resolve_review`
— the same primitives the manual ``kb review apply-triage`` path uses.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from psycopg.types.json import Jsonb

from kbcore import consolidation, review
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.review_apply_rails import COUNT_KEYS, STAMP_KIND, Row, plan_run
from kbcore.review_apply_rows import (
    close_cluster_winner,
    invalidate_dead_dup,
    mark_triage_unresolvable,
)
from kbcore.review_undo import UNDOABLE_KINDS, undo_auto_applied  # noqa: F401 — public face
from kbcore.triage_sql import sql_batch_reserved

logger = logging.getLogger("kbcore.review_apply")


def _claim(qid: int, stamp: dict[str, Any]) -> dict[str, Any] | None:
    """STATE GUARD + STAMP in ONE transaction: re-check the state, then stamp the row.

    The guarded UPDATE closes the batch's only race window — between selection
    and apply a human may have promoted, rejected, superseded or dismissed the
    row, and any of those makes the machine's verdict stale. Matching nothing
    (returns None) means "raced": the caller skips SILENTLY, as the design
    requires — a human's action is never reported as an automation skip. Else the
    stamp the row carried before comes back ({} for none), for :func:`_unclaim`. A
    veto in it stands in the new stamp too, for a run that is cut off right here.

    Stamping BEFORE the flip is deliberate. A crash between the two leaves a
    stamped-but-open row whose item is still active, which the NEXT run simply
    re-selects and re-applies (the stamp is overwritten). The reverse ordering
    would lose the undo record for an already-flipped item.
    """
    with transaction() as conn:
        row = conn.execute(
            f"""
            WITH before AS (
              SELECT rq.id, rq.detail->'auto_resolution' AS stamp
              FROM review_queue rq
              JOIN items i ON i.id = rq.item_id
              LEFT JOIN sources s ON s.id = i.source_id
              WHERE rq.id = %(qid)s
                AND rq.resolved = false
                AND i.status = 'active'
                AND COALESCE(s.trust, 'verified') = 'unverified'
                AND (%(manual)s OR NOT {sql_batch_reserved(unanswered=True)})
              FOR UPDATE OF rq
            )
            UPDATE review_queue rq
            SET detail = COALESCE(rq.detail, '{{}}'::jsonb) || jsonb_build_object(
              'auto_resolution', %(stamp)s::jsonb || CASE WHEN before.stamp ? 'undone_at'
                THEN jsonb_build_object('prior_undone_at', before.stamp->'undone_at')
                ELSE '{{}}'::jsonb END)
            FROM before WHERE rq.id = before.id
            RETURNING before.stamp
            """,  # noqa: S608 — constant SQL fragment
            {"stamp": Jsonb(stamp), "qid": qid, "manual": "by" in stamp},
        ).fetchone()
    return None if row is None else (row[0] or {})


def _canonical_still_active(item_id: int | None) -> bool:
    """The dup target must be alive AT FLIP TIME (see the call site)."""
    if item_id is None:
        return False
    with connect() as conn:
        r = conn.execute("SELECT status FROM items WHERE id = %s", (item_id,)).fetchone()
    return bool(r and r[0] == "active")


def _unclaim(qid: int, prior: dict[str, Any]) -> None:
    """Release a claimed row so a later run re-evaluates it against fresh state. It gets the
    stamp back that it had: an ``undone_at`` in it is the owner's veto."""
    with transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET detail = (detail - 'auto_resolution') || %s "
            "WHERE id = %s AND NOT resolved",
            (Jsonb({"auto_resolution": prior} if prior else {}), qid),
        )


def _apply_one(row: Row, cooling_days: int, batch: str, *, by: str | None = None) -> bool:
    """Claim + flip ONE row. True when the item was actually retired.

    Everything for this row happens in its OWN transaction(s) — never one giant
    batch transaction — so a crash mid-run loses at most this row's flip.
    """
    stamp: dict[str, Any] = {
        "kind": STAMP_KIND,
        "action": row.action,
        "at": datetime.now(UTC).isoformat(),
        "cooling_days": cooling_days,
        "batch": batch,
    }
    if by:  # not the nightly
        stamp["by"] = by
    if row.action == "reject_duplicate":
        stamp["dup_of"] = row.dup_of
    if (prior := _claim(row.qid, stamp)) is None:
        return False
    try:
        if row.action == "reject_noise":
            review.reject(row.qid)  # archives the item + resolves the row
            return True
        # RE-CHECK THE CANONICAL AT APPLY TIME, not just at selection. Within one
        # batch a reject_noise row can archive the canonical BEFORE this
        # reject_duplicate row flips (verifier reproduced it: B archived first,
        # then A retired as a duplicate whose derived_from pointed at the dead B).
        # mark_duplicate re-checks only the DUP's status, so the canonical's
        # liveness is this call's responsibility. A dead canonical means the
        # cluster changed under us — leave the row for the next run to re-select
        # against fresh cluster state rather than guessing a new canonical here.
        if not _canonical_still_active(row.dup_of):
            logger.info(
                "auto-apply: canonical %s no longer active; row %s deferred",
                row.dup_of,
                row.qid,
            )
            _unclaim(row.qid, prior)
            return False
        if consolidation.mark_duplicate(row.item_id, row.dup_of):
            review.resolve_review(row.qid)
            return True
        # Item retired between claim and flip: leave the row open — the nightly
        # moot sweep (review_auto.close_moot_rows) closes it as 'item_retired'.
        logger.warning("auto-apply: item %s not active; row %s left open", row.item_id, row.qid)
        _unclaim(row.qid, prior)
    except Exception:  # noqa: BLE001 — per-row isolation; one bad row must not abort the run
        logger.exception("auto-apply of review row %s failed", row.qid)
        if _canonical_still_active(row.item_id):  # nothing happened to it: no stamp either
            _unclaim(row.qid, prior)
    return False


def auto_apply_rejects(cap: int | None = None, *, dry_run: bool = False) -> dict[str, int]:
    """Apply stored ``reject_noise`` / ``reject_duplicate`` triage suggestions.

    Returns the run's counts (all in ``review_apply_rails.COUNT_KEYS``). The rails
    (:func:`plan_run` partitions the candidates; first rail that stops a row wins):

    1. COOLING-OFF — ``detail.triage.at`` >= ``kb_auto_apply_cooling_days`` (3) old
       (owner saw >= 3 digests, veto=resolve); missing stamp fails CLOSED (skipped_cooling).
    2. ACCESS EXCLUSION — any access_log hit in 30 days hands it back (skipped_accessed).
    3. OPEN CONTRADICTION — an item that is a side of one stays, whatever the verdict,
       until that row is settled (skipped_contested).
    4. TARGET LIVENESS + JURISDICTION (reject_duplicate) — the six-way partition in
       :mod:`kbcore.review_apply_dups`. A cluster-winner row is CLOSED as a keep
       (skipped_cluster_winner), never retired; a provably-dead ``dup_of`` is
       RE-QUEUED once for a fresh verdict (:func:`invalidate_dead_dup`;
       triage_invalidated, ``kb_triage_invalidate_cap`` 0=off) and stamped
       TERMINAL if that verdict names the same dead target again
       (triage_unresolvable); a live-but-refusable target, a cross-project
       retirement and a pair the twin linker already joined are each counted and
       left strictly alone.
    5. STATE GUARD (re-checked atomically by :func:`_claim`) + STAMP
       (``detail.auto_resolution`` = the undo record for a retirement).

    A human-raced row is skipped SILENTLY. ``cap`` (None -> ``kb_auto_apply_cap``,
    300) bounds THE RUN's row dispositions — retirements first, then winner closes
    out of whatever budget is left (neg unbounded, 0 none). Winners are cheap
    flips, but the cap is the blast-radius rail and the docs describe it as
    covering auto-apply, so it covers all of it. ``dry_run`` writes NOTHING;
    ``kb_auto_apply_enabled=false`` = kill switch (all zeros, no DB).
    """
    counts = dict.fromkeys(COUNT_KEYS, 0)
    if not settings.kb_auto_apply_enabled:
        return counts
    cooling = max(0, int(settings.kb_auto_apply_cooling_days))
    limit = settings.kb_auto_apply_cap if cap is None else int(cap)
    plan = plan_run(cooling, counts)
    attempted = plan.eligible if limit < 0 else plan.eligible[: max(0, limit)]
    counts["eligible_remaining"] = len(plan.eligible) - len(attempted)
    batch = datetime.now(UTC).isoformat()
    for r in attempted:
        key = "applied_noise" if r.action == "reject_noise" else "applied_duplicate"
        if dry_run or _apply_one(r, cooling, batch):
            counts[key] += 1
    # Cluster winners: closed (never retired), out of the SAME cap the retirements
    # spent from — a run that hits its cap stops writing entirely.
    left = -1 if limit < 0 else max(0, limit - len(attempted))
    winners = plan.cluster_winners if left < 0 else plan.cluster_winners[:left]
    counts["cluster_winner_remaining"] = len(plan.cluster_winners) - len(winners)
    for r in winners:
        if dry_run or close_cluster_winner(r.qid, batch=batch):
            counts["cluster_winners_closed"] += 1
    # Provably-dead dup targets: re-queued for a fresh verdict under their own cap.
    inv_cap = int(settings.kb_triage_invalidate_cap)
    dead = plan.dead_dup_targets if inv_cap < 0 else plan.dead_dup_targets[: max(0, inv_cap)]
    for r in dead:
        if dry_run or invalidate_dead_dup(r.qid):
            counts["triage_invalidated"] += 1
    # Second lap around the loop: stamped terminal instead (counted in plan_run,
    # so the gauge is the row's STATE and the write only happens once).
    if not dry_run:
        for r in plan.repeat_dead_targets:
            mark_triage_unresolvable(r.qid, "dup_target_dead_after_retriage")
    if not dry_run and any(
        (counts["applied_noise"], counts["applied_duplicate"], counts["triage_invalidated"])
    ):
        logger.info("auto-apply batch %s: %s", batch, counts)
    return counts
