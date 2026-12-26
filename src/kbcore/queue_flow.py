"""kbcore.queue_flow — how much text comes into the extraction queue, and how much is read
(PLAN.md §7.3).

The capacity question in one line: does the nightly pass read text faster than the
sessions write it, and if so, when is the queue empty? Sizes are the bytes of the
queued text (``octet_length`` reads the stored size; a large value is not fetched).
Rates are averages over the last :data:`WINDOW_DAYS` days, because one night says
little: a battery pause or a weekend changes it by a factor of three. Read only.

WAITING is what the drain may still take (kbcore.queue_groups._DRAINABLE): pending
rows, and failed rows under the retry budget. READ is what left the queue: rows
extracted, or failed for good (``attempts`` at :data:`~kbcore.ingest_queue.MAX_ATTEMPTS`).
A row that failed and will be retried is still waiting. Drain cost is instead
attributed to landed windows, independently of when their rows leave the queue.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg.rows import dict_row

from kbcore.db import connect
from kbcore.ingest_queue import MAX_ATTEMPTS
from kbcore.queue_checkpoint import CHECKPOINT_KEY, CHECKPOINT_VERSION
from kbcore.queue_groups import COALESCE_MAX_WAIT_HOURS, COALESCE_QUIET_MINUTES, GROUP_URI_SQL

WINDOW_DAYS = 7
MIN_HISTORY_DAYS = 6  # with the current run, a nightly service then covers the week
_MB = 1_000_000

# 'duplicate' rows are never read, so they do not count as text coming in either.
_WAITING = "(status = 'pending' OR (status = 'failed' AND attempts < %(maxa)s))"
_LEFT = "(status = 'extracted' OR (status = 'failed' AND attempts >= %(maxa)s))"
_SQL = f"""
SELECT
  COALESCE(sum(octet_length(content)) FILTER (WHERE {_WAITING}), 0) AS pending_b,
  count(*) FILTER (WHERE {_WAITING}) AS pending_rows,
  extract(epoch FROM now() - min(created_at) FILTER (WHERE {_WAITING})) / 3600 AS oldest_h,
  COALESCE(sum(octet_length(content)) FILTER (
    WHERE {_LEFT} AND processed_at >= %(since)s), 0) AS run_b,
  count(*) FILTER (WHERE {_LEFT} AND processed_at >= %(since)s) AS run_rows,
  COALESCE(sum(octet_length(content)) FILTER (
    WHERE status <> 'duplicate' AND created_at >= now() - make_interval(days => %(days)s)), 0)
    AS in_b,
  COALESCE(sum(octet_length(content)) FILTER (
    WHERE {_LEFT} AND processed_at >= now() - make_interval(days => %(days)s)), 0) AS read_b,
  COALESCE(sum(CASE
    WHEN jsonb_typeof(meta->%(cpkey)s::text->'done') = 'array'
         AND meta->%(cpkey)s::text->>'v' = %(cpversion)s::text
    THEN jsonb_array_length(meta->%(cpkey)s::text->'done') END)
    FILTER (WHERE {_WAITING}), 0) AS banked
FROM ingest_queue
"""


def waiting() -> tuple[int, int, datetime | None]:
    """What waits now: rows, bytes, and since when the oldest does. Without the rest of
    :func:`queue_flow`, which reads every row of the table: a page asks for this one."""
    with connect() as conn:
        return conn.execute(
            "SELECT count(*), COALESCE(sum(octet_length(content)), 0), min(created_at) "
            f"FROM ingest_queue WHERE {_WAITING}",  # noqa: S608 — a constant fragment
            {"maxa": MAX_ATTEMPTS},
        ).fetchone()


def waiting_groups() -> list[tuple[str, list[int], bool]]:
    """Include sessions still being written and those that can only be retried tomorrow."""
    with connect() as conn:
        return conn.execute(
            f"SELECT {GROUP_URI_SQL} AS uri, array_agg(id ORDER BY id), "
            "min(created_at) < now() - make_interval(hours => %(wait)s) AND "
            "max(created_at) >= now() - make_interval(mins => %(quiet)s) AS overdue "
            f"FROM ingest_queue WHERE {_WAITING} GROUP BY project, uri ORDER BY min(id)",
            {
                "maxa": MAX_ATTEMPTS,
                "wait": COALESCE_MAX_WAIT_HOURS,
                "quiet": COALESCE_QUIET_MINUTES,
            },
        ).fetchall()


def waiting_texts() -> Iterator[dict[str, Any]]:
    """Fetch just one group's text at a time, without a transaction across the count."""
    groups = waiting_groups()
    if not groups:
        return
    with connect() as conn:
        conn.autocommit = True
        with conn.cursor(row_factory=dict_row) as cur:
            for uri, ids, overdue in groups:
                cur.execute(
                    "SELECT id, kind, content, meta FROM ingest_queue "
                    "WHERE id = ANY(%s) ORDER BY id",
                    (ids,),
                )
                yield {"group_uri": uri, "rows": cur.fetchall(), "overdue": overdue}


def queue_flow(since: datetime) -> dict[str, Any]:
    """The queue's figures: what waits now, what was read since ``since`` (the run's
    start), the daily rates in and out, and the days until the queue is empty at those
    rates — None while text comes in at least as fast as it is read. ``banked_windows``
    are windows already read of sessions that still wait: their rows leave the queue only
    with the last window, so ``pending_bytes`` holds them in full."""
    with connect() as conn:
        args = {"since": since, "days": WINDOW_DAYS, "maxa": MAX_ATTEMPTS}
        args |= {"cpkey": CHECKPOINT_KEY, "cpversion": CHECKPOINT_VERSION}
        row = conn.execute(_SQL, args).fetchone()
    pending_b, pending_rows, oldest_h, run_b, run_rows, in_b, read_b, banked = row
    in_day, read_day = in_b / _MB / WINDOW_DAYS, read_b / _MB / WINDOW_DAYS
    pending_mb = pending_b / _MB
    clears = pending_mb / (read_day - in_day) if read_day > in_day else None
    # Bytes stay exact for the arithmetic (the cost per MB, an empty queue); the MB
    # values are rounded for reading only.
    return {
        "pending_bytes": pending_b,
        "pending_mb": round(pending_mb, 2),
        "pending_rows": pending_rows,
        "banked_windows": int(banked),
        "oldest_pending_h": None if oldest_h is None else round(float(oldest_h), 1),
        "read_run_bytes": run_b,
        "read_run_mb": round(run_b / _MB, 2),
        "read_run_rows": run_rows,
        "in_mb_per_day": round(in_day, 2),
        "read_mb_per_day": round(read_day, 2),
        "days_to_clear": 0.0 if not pending_b else (None if clears is None else round(clears, 1)),
        "window_days": WINDOW_DAYS,
    }


def capacity_metrics(
    flow: dict[str, Any], work: dict[str, Any], jobs: int, counted: int | None = None
) -> dict[str, Any]:
    """Rates from landed windows; raw-byte samples are weighted by group size. The backlog
    is what waits minus the windows of it that are already read."""
    seconds = flow["drain_model_s"]
    tokens = work.get("tokens", 0)
    attributed = work.get("attributed_bytes", 0)
    sample_bytes = work.get("sample_bytes", 0)
    density = work.get("sample_windows", 0) * _MB / sample_bytes if sample_bytes else None
    per_window = seconds / jobs if jobs else None
    backlog = counted
    if backlog is None and density is not None:
        waiting = flow["pending_bytes"] * density / _MB
        backlog = max(0.0, waiting - flow.get("banked_windows", 0))
    return {
        "window_tokens": tokens,
        "attributed_bytes": round(attributed, 1),
        "drain_s_per_window": round(per_window, 1) if per_window is not None else None,
        "drain_s_per_ktok": round(seconds * 1000 / tokens, 1) if tokens else None,
        "drain_s_per_mb": round(seconds * _MB / attributed, 1) if attributed else None,
        "windows_per_raw_mb": round(density, 3) if density is not None else None,
        "windows_per_raw_mb_groups": work.get("groups", 0),
        "backlog_counted": counted is not None,
        "backlog_windows": round(backlog) if backlog is not None else None,
        "backlog_drain_h": round(backlog * per_window / 3600, 1)
        if backlog is not None and per_window is not None
        else None,
    }


def _run_start(started: str | None, written: datetime) -> datetime:
    """When a report's run began; a report without a usable start counts from its writing."""
    try:
        at = datetime.fromisoformat(started or "")
    except ValueError:
        return written
    return at if at.tzinfo else written


def last_window_seconds() -> float | None:
    """A night that read nothing has no rate of its own for the waiting windows."""
    with connect() as conn:
        row = conn.execute(
            "SELECT meta->'capacity'->'drain_s_per_window' FROM items "
            "WHERE project = %s AND type = %s AND meta->>'consolidation' = 'true' "
            "AND jsonb_typeof(meta->'capacity'->'drain_s_per_window') = 'number' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            ("kb-system", "report"),
        ).fetchone()
    return row[0] if row else None


def drain_deficit(flow: dict[str, Any]) -> float | None:
    """Seven-day incoming work minus model drain hours, including the current run.

    Negative means a surplus of drain time. None means NOT KNOWN, never "no shortage": the
    current run gave no density or cost per window, or the runs with capacity figures do
    not reach :data:`MIN_HISTORY_DAYS` days back, so seven days of intake would stand
    against fewer days of drain. Only runs that began inside the seven days count, else
    last week's run of the same night could be an eighth.
    """
    density, cost = flow.get("windows_per_raw_mb"), flow.get("drain_s_per_window")
    if density is None or cost is None:
        return None
    with connect() as conn:
        rows = conn.execute(
            "SELECT meta->'capacity', meta->>'run_started_at', created_at "
            "FROM items WHERE project = %s AND type = %s "
            "AND meta->>'consolidation' = 'true' "
            "AND created_at >= now() - make_interval(days => %s) "
            "AND jsonb_typeof(meta->'capacity') = 'object'",
            ("kb-system", "report", WINDOW_DAYS),
        ).fetchall()
    now = datetime.now(UTC)
    runs = [(_run_start(started, written), cap) for cap, started, written in rows]
    runs = [run for run in runs if run[0] >= now - timedelta(days=WINDOW_DAYS)]
    if not runs or min(at for at, _ in runs) > now - timedelta(days=MIN_HISTORY_DAYS):
        return None
    spent = sum(float(cap.get("drain_model_s") or 0) for _, cap in runs)
    incoming = flow["in_mb_per_day"] * WINDOW_DAYS * density * cost
    return round((incoming - spent - flow["drain_model_s"]) / 3600, 1)
