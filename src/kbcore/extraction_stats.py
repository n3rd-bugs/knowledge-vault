"""kbcore.extraction_stats — how much of what the extractors found was refused.

Read from the queue, where each session books its totals once. A review row will not do:
it carries its window's total on every item saved, and a window that saved nothing has none.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from kbcore.db import connect
from kbcore.queue_checkpoint import CHECKPOINT_KEY

WINDOW_DAYS = 7

# An unfinished session has no totals yet; its checkpoint holds those of the windows read
# so far. 'at' is always UTC in ISO form, so it compares as text and a bad one cannot raise.
_SQL = """
SELECT COALESCE(sum(rejected), 0), COALESCE(sum(saved), 0) FROM (
  SELECT rejected_count AS rejected, saved_count AS saved
  FROM ingest_queue WHERE status = 'extracted' AND processed_at >= %(since)s
  UNION ALL
  SELECT CASE WHEN jsonb_typeof(cp->'rejected') = 'number' THEN (cp->>'rejected')::numeric END,
         CASE WHEN jsonb_typeof(cp->'saved') = 'number' THEN (cp->>'saved')::numeric END
  FROM (SELECT meta->%(cpkey)s::text AS cp FROM ingest_queue WHERE status <> 'extracted') q
  WHERE cp->>'at' >= %(since_text)s
) windows
"""


def extraction_stats() -> tuple[int, int]:
    """``(rejected, saved)`` over the sessions read in the last :data:`WINDOW_DAYS` days,
    each window counted once. Extractions that bypass the queue (``kb ingest-session``)
    are not in it. The limit keeps a bad week visible, and leaves out the rows from before
    August 2026, which repeat their session's total."""
    since = datetime.now(UTC) - timedelta(days=WINDOW_DAYS)
    args = {"since": since, "since_text": since.isoformat(), "cpkey": CHECKPOINT_KEY}
    with connect() as conn:
        row = conn.execute(_SQL, args).fetchone()
    return int(row[0]), int(row[1])
