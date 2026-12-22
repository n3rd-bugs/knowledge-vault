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
A row that failed and will be retried is still waiting; the model time it cost is in
the run's model time all the same, so the cost per MB read is the cost per MB that
left the queue, failures and lost work included.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from kbcore.db import connect
from kbcore.ingest_queue import MAX_ATTEMPTS

WINDOW_DAYS = 7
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
    WHERE {_LEFT} AND processed_at >= now() - make_interval(days => %(days)s)), 0) AS read_b
FROM ingest_queue
"""


def queue_flow(since: datetime) -> dict[str, Any]:
    """The queue's figures: what waits now, what was read since ``since`` (the run's
    start), the daily rates in and out, and the days until the queue is empty at those
    rates — None while text comes in at least as fast as it is read."""
    with connect() as conn:
        args = {"since": since, "days": WINDOW_DAYS, "maxa": MAX_ATTEMPTS}
        row = conn.execute(_SQL, args).fetchone()
    pending_b, pending_rows, oldest_h, run_b, run_rows, in_b, read_b = row
    in_day, read_day = in_b / _MB / WINDOW_DAYS, read_b / _MB / WINDOW_DAYS
    pending_mb = pending_b / _MB
    clears = pending_mb / (read_day - in_day) if read_day > in_day else None
    # Bytes stay exact for the arithmetic (the cost per MB, an empty queue); the MB
    # values are rounded for reading only.
    return {
        "pending_bytes": pending_b,
        "pending_mb": round(pending_mb, 2),
        "pending_rows": pending_rows,
        "oldest_pending_h": None if oldest_h is None else round(float(oldest_h), 1),
        "read_run_bytes": run_b,
        "read_run_mb": round(run_b / _MB, 2),
        "read_run_rows": run_rows,
        "in_mb_per_day": round(in_day, 2),
        "read_mb_per_day": round(read_day, 2),
        "days_to_clear": 0.0 if not pending_b else (None if clears is None else round(clears, 1)),
        "window_days": WINDOW_DAYS,
    }
