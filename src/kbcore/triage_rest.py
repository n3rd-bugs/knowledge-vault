"""kbcore.triage_rest — which rows triage asks next, and a row that stored nothing RESTS.

THE DEFECT (KB 68379, 2026-11-14..18). :func:`kbcore.review_triage.run_triage` asks each
pending row with a per-content seed, so a row the judge cannot answer fails the same way
every time — and a failure left it untriaged at the head of the oldest-first queue. Review
row 55403's gemma4 reply thought to the 16,384-token window (~144 s) and read as
unparseable in every weekend top-up slice (7 in one night) and on every night: 16 times.
The failure belongs to the DRAW, not the row: probed at seeds +1, +2 and +3 it answered in
16-28 s. So the judge now asks one more seed (:func:`kbcore.llm.triage_extraction`), and a
row whose attempt still stores nothing — no draw parsed, or every verdict was one
``_validate_triage`` refuses — is stamped here, skipped by :func:`pending_triage` for
:data:`REST_DAYS`, and then asked two FRESH draws (seed +2k, +2k+1 after k failures), after
every fresh row, so the rest is a cost bound rather than a dead end.

THE STAMP lives on the row: ``detail.triage_failed = {at, at_epoch, model, scope, count}``,
merged into an OPEN, still untriaged row (additive enrichment, Invariant 5: nothing is
deleted, the row stays open and untriaged — the digest's never_triaged_open still counts it
and quiet expiry still waits for a verdict). It rests the row only under the generation
:func:`scope` that wrote it — the extract model, num_ctx and the output cap — so a model
swap or a reverted cap re-admits every rested row at once. A verdict stored later moves the
stamp aside to ``triage_failed_prior`` (store_triage), so a re-queue never reads as resting.
Fail-open: a stamp that cannot be written is logged and the row is asked again next run, as
before.

THE BREAKER. A systemic fault (a broken model, an output cap set below the replies, a
prompt every verdict fails) would otherwise stamp the whole batch and double its GPU bill.
:class:`NoVerdictGuard` stands triage down for the rest of the run once FRESH rows stop
yielding verdicts; rows due for a retry neither count toward it nor trip it.

Counts (rows rested, verdicts from a later draw, stand-downs) reach the run report as the
nested ``triage_rest`` meta — never the indexed body (kbcore.report_meta). Why a batch
stopped before its end waits in :data:`STAND_DOWN` until the nightly step takes it. The
JSON-path SQL is spelled once, in :mod:`kbcore.triage_sql`.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.search_rank import COLLAPSE_PARITY_SUFFIX
from kbcore.triage_sql import (
    TRIAGE_FAILED_KEY_SQL,
    sql_has_triage,
    sql_judge_doubted,
    sql_not_triaged,
    sql_triage_attempts,
    sql_triage_resting,
    sql_triage_stamped,
)

logger = logging.getLogger("kbcore.review_triage")

REST_DAYS = 7
# A stamp is written mid-run and read at the start of a later run: the slack keeps "a week"
# at seven nightly runs, not eight (kbworker.contradiction_blanks' rule).
_REST = timedelta(days=REST_DAYS) - timedelta(hours=12)
_FUTURE_SLACK = timedelta(hours=1)  # a stamp dated past now + this is a clock fault
MAX_ATTEMPT = 50  # draw offsets stay small whatever a stamp says
# Stand down after this many FRESH rows in a row give no verdict, or once half of at
# least BREAKER_MIN fresh rows have (measured normal: <= 2 per ~300-row night, scattered).
BREAKER_CONSECUTIVE = 3
BREAKER_MIN = 6

#: Since the last :func:`take_counts`: rows rested, verdicts from a draw past the production
#: seed, batches stood down by the breaker, and how many of the rows asked came first because
#: the second judge doubted them or a session was shown them (the run report's meta).
STATS: dict[str, int] = dict.fromkeys(
    ("rested", "later_draw_verdicts", "breaker", "doubted", "shown"), 0
)

# Reasons a batch gives itself; the others are its caller's guard ("deadline", "battery"...).
MODEL_UNAVAILABLE = "model unavailable"
NO_VERDICT = "no verdict"  # the breaker below; the contradiction step uses the same words

#: ``reason -> rows left open`` of the last batch that stopped early, until taken.
STAND_DOWN: dict[str, int] = {}


def scope() -> str:
    """The generation settings a failure is scoped to: another model, window or output cap
    can answer what this one could not."""
    return (
        f"{settings.kb_extract_model}|ctx={settings.kb_llm_num_ctx}|np={settings.llm_num_predict}"
    )


def params(now: datetime | None = None) -> dict[str, Any]:
    """The named values of the :mod:`kbcore.triage_sql` rest fragments."""
    at = now or datetime.now(UTC)
    return {
        "rest_scope": scope(),
        "rest_since": (at - _REST).timestamp(),
        "rest_ceil": (at + _FUTURE_SLACK).timestamp(),
    }


def rest_status(stamp: dict[str, Any], now: datetime | None = None) -> str:
    """Where a row stamped ``stamp`` stands — the review list's words for why it waits."""
    at = now or datetime.now(UTC)
    when = stamp.get("at_epoch")
    if stamp.get("scope") != scope() or not isinstance(when, int | float):
        return "another model or setting failed it: asked afresh"
    until = datetime.fromtimestamp(when, UTC) + _REST
    if until > at and when <= (at + _FUTURE_SLACK).timestamp():
        return f"resting until {until:%Y-%m-%d %H:%M} UTC, then two fresh draws"
    return "due again: two fresh draws after the fresh rows"


def pending_triage(limit: int) -> list[dict[str, Any]]:
    """Open ``unverified_extraction`` rows with NO stored triage that are not resting:
    fresh rows first, then rows due for a retry, each with ``attempt`` = its failures under
    the current :func:`scope`.

    The order of the fresh rows: items that the second judge doubted, and rows stamped with a
    priority (an existence check, the stamp is an object); then items that a session was
    shown, the latest first; then the rest, oldest first, because a row can only expire after
    a verdict. The first kind takes at most half of a batch, so that a night with many of them
    still reaches the others. A copy that search folded into another item was not shown.

    Each row joins its item (id/project/type/title/body/tags) plus the item's access_log
    count — the judge weighs whether the knowledge was ever recalled — whether the second
    judge ``doubted`` it, and ``unresolved_refs`` (audit 2026-07-26 FIX 2): the identifiers
    the item cites that resolve to NOTHING.
    One parameterized query; ``limit`` bounds the nightly GPU spend (``<= 0`` returns
    nothing — the kill switch rides the batch knob).
    """
    if limit <= 0:
        return []
    first = f"({sql_judge_doubted()} OR COALESCE(rq.detail, '{{}}'::jsonb) ? 'priority')"
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT rq.id, i.id, i.project, i.type, i.title, i.body, i.tags,
                   COALESCE(seen.times, 0), COALESCE(i.meta, '{{}}'::jsonb),
                   {sql_triage_attempts()}, {sql_judge_doubted()}, seen.shown_at IS NOT NULL
            FROM review_queue rq
            JOIN items i ON i.id = rq.item_id
            LEFT JOIN (  -- access_log has no index on item_id: read it once, not per row
                SELECT item_id, count(*) AS times,
                       max(ts) FILTER (WHERE tool NOT LIKE %(folded)s) AS shown_at
                FROM access_log GROUP BY item_id
            ) seen ON seen.item_id = i.id
            WHERE rq.resolved = false
              AND rq.reason = 'unverified_extraction'
              AND {sql_not_triaged()}
              AND NOT {sql_triage_resting()}
            ORDER BY ({sql_triage_stamped()}),
                     ({first} AND %(half)s >= row_number() OVER (
                         PARTITION BY ({sql_triage_stamped()}), {first}
                         ORDER BY seen.shown_at DESC NULLS LAST, rq.id)) DESC,
                     seen.shown_at DESC NULLS LAST, rq.id
            LIMIT %(limit)s
            """,  # noqa: S608 — constant fragments only; every value rides a parameter
            {
                **params(),
                "limit": limit,
                "half": (limit + 1) // 2,
                "folded": f"%{COLLAPSE_PARITY_SUFFIX}",
            },
        ).fetchall()
    return [
        {
            "queue_id": r[0],
            "item": {
                "id": r[1],
                "project": r[2],
                "type": r[3],
                "title": r[4],
                "body": r[5],
                "tags": list(r[6] or []),
                "unresolved_refs": list(
                    (r[8] or {}).get("unresolved_refs") or [] if isinstance(r[8], dict) else []
                ),
                "doubted": bool(r[10]),
            },
            "usage_count": int(r[7]),
            "attempt": max(0, min(int(r[9]), MAX_ATTEMPT)),
            "shown": bool(r[11]),
        }
        for r in rows
    ]


def note_asked(row: dict[str, Any]) -> None:
    """Count why a row of :func:`pending_triage` came before the oldest ones."""
    for reason, applies in (("doubted", row["item"]["doubted"]), ("shown", row["shown"])):
        STATS[reason] += applies


def rest_failed_triage(queue_id: int) -> bool:
    """Stamp an OPEN, still untriaged row whose attempt stored nothing; True when stamped.

    A row resolved or triaged since the batch was selected is left alone. Never raises:
    the nightly loop must not die on its own bookkeeping."""
    now = datetime.now(UTC)
    values = {**params(now), "at": now.isoformat(), "at_epoch": now.timestamp()}
    values |= {"model": settings.kb_extract_model, "qid": queue_id}
    try:
        with transaction() as conn:
            row = conn.execute(
                f"""
                UPDATE review_queue
                SET detail = COALESCE(detail, '{{}}'::jsonb) || jsonb_build_object(
                    {TRIAGE_FAILED_KEY_SQL}, jsonb_build_object(
                        'at', %(at)s::text, 'at_epoch', %(at_epoch)s::numeric,
                        'model', %(model)s::text, 'scope', %(rest_scope)s::text,
                        'count', {sql_triage_attempts("detail")} + 1))
                WHERE id = %(qid)s AND resolved = false AND NOT ({sql_has_triage("detail")})
                RETURNING detail->{TRIAGE_FAILED_KEY_SQL}->>'count'
                """,  # noqa: S608 — constant triage-SQL fragments; every value rides a parameter
                values,
            ).fetchone()
    except Exception:  # noqa: BLE001 — fail-open: the row is asked again next run
        logger.exception("triage of row %s: rest stamp not written; asked again next run", queue_id)
        return False
    if row is None:
        return False
    STATS["rested"] += 1
    logger.warning(
        "triage of row %s stored nothing (failed attempt %s under %s); resting %d days",
        queue_id,
        row[0],
        settings.kb_extract_model,
        REST_DAYS,
    )
    return True


class NoVerdictGuard:
    """One batch's breaker: True from :meth:`record` once FRESH rows stop yielding verdicts
    (module docstring); a trip also refuses every later batch until :func:`take_counts`
    (a run's start), so the weekend top-up's slices cannot stamp three rows each."""

    def __init__(self) -> None:
        self.fresh = self.failed = self.streak = 0

    def tripped(self) -> bool:
        return STATS["breaker"] > 0

    def record(self, fresh: bool, ok: bool) -> bool:
        """Note one attempted row (``fresh``: no earlier failure in this scope); True when
        the batch must stand down."""
        if not fresh:
            return False
        self.fresh += 1
        self.failed += not ok
        self.streak = 0 if ok else self.streak + 1
        if self.streak >= BREAKER_CONSECUTIVE or (
            self.fresh >= BREAKER_MIN and 2 * self.failed >= self.fresh
        ):
            STATS["breaker"] += 1
            logger.warning(
                "triage standing down: %d of %d fresh row(s) gave no verdict (%d in a row) — "
                "a broken model, an output cap below the replies, or a prompt every verdict "
                "fails? The rest of this run's triage is skipped",
                self.failed,
                self.fresh,
                self.streak,
            )
            return True
        return False


def note_stand_down(reason: str, left: int) -> None:
    """Remember why the running batch stopped and how many of its rows it left open."""
    STAND_DOWN.clear()
    STAND_DOWN[reason] = left


def take_stand_down() -> tuple[str, int] | None:
    """``(reason, rows left)`` of the batch that just stopped early, once; None if it did not."""
    return STAND_DOWN.popitem() if STAND_DOWN else None


def take_counts() -> dict[str, int]:
    """The counts since the last call (non-zero only), then reset them — which also clears a
    breaker trip, so a new run starts with triage enabled."""
    STAND_DOWN.clear()
    out = {k: v for k, v in STATS.items() if v}
    STATS.update(dict.fromkeys(STATS, 0))
    return out
