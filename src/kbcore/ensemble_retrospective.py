"""Read-only retrospective of single-model extractions and their review labels.

Two opinions about the same items, never added up: what a person decided in the review
queue, and what the nightly triage said. The triage model is itself one of the extractors,
so its verdicts alone cannot decide between them, and a suggestion that a person only
applied in bulk is still the model's opinion.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import psycopg

from kbcore import scope
from kbcore.bench_pairs import _read_only
from kbcore.review_apply_rows import WINNER_STAMP_KIND
from kbcore.review_triage import APPLIED_NOTE
from kbcore.triage_sql import sql_closed_by_hand, sql_triage_field

# The primary model changed on October 26; earlier labels are not comparable.
PRIMARY_SWAP = datetime(2026, 10, 26, tzinfo=UTC)
#: Every action triage may store (llm.TRIAGE_ACTIONS), and the column it counts in. A
#: duplicate is a good note that came twice, so it is not a rejection.
LABELS = {"keep": "keep", "reject_noise": "reject", "reject_duplicate": "duplicate"}

_ACTION = sql_triage_field("action")
_KIND = "rq.detail->'auto_resolution'->>'kind'"
_UNDONE = "rq.detail->'auto_resolution'->>'undone_at' IS NOT NULL"

# What a person decided about a row; needs the columns i.trust, i.status, i.repaired and the
# value %(applied)s. `kb repair resend-dups` archives re-sent copies and closes their rows
# without a stamp: that is no opinion about the note, so it is told apart by its mark in the
# item's meta.
OWNER_VERDICT = f"""CASE
  WHEN NOT rq.resolved THEN NULL
  WHEN i.trust = 'verified' THEN 'keep'
  WHEN i.status = 'archived' AND rq.detail->>'resolution' IS DISTINCT FROM %(applied)s
       AND {sql_closed_by_hand()} AND NOT i.repaired THEN 'reject'
END"""
_MACHINE = f"""CASE
  WHEN {sql_triage_field("batch")} IS NOT NULL THEN NULL  -- a strong model's, review_verdicts
  WHEN {_ACTION} = 'keep' THEN 'keep'
  WHEN {_KIND} = 'dismissed' OR {_UNDONE} THEN NULL
  WHEN {_KIND} = ANY(%(winners)s) THEN 'keep'
  WHEN {_ACTION} = 'reject_noise' THEN 'reject'
  WHEN {_ACTION} = 'reject_duplicate' THEN 'duplicate'
END"""
# The two verdicts are picked apart: a later promotion can add a second row without a triage
# verdict, and that must not hide the first one.
_SQL = f"""
WITH selected AS (
  SELECT i.id, i.meta->'extraction_pipeline'->'found_by'->>0 AS model, i.status, s.trust,
         i.meta ? 'repair' AS repaired
  FROM items i LEFT JOIN sources s ON s.id = i.source_id
  WHERE i.created_at >= %(since)s
    AND jsonb_typeof(i.meta->'extraction_pipeline'->'found_by') = 'array'
    AND jsonb_array_length(CASE
      WHEN jsonb_typeof(i.meta->'extraction_pipeline'->'found_by') = 'array'
      THEN i.meta->'extraction_pipeline'->'found_by' ELSE '[]'::jsonb END) = 1
), verdicts AS (
  SELECT i.id, rq.id AS qid, {OWNER_VERDICT} AS owner, {_MACHINE} AS machine
  FROM selected i JOIN review_queue rq ON rq.item_id = i.id
  WHERE rq.reason = 'unverified_extraction'
), newest AS (
  SELECT id, (array_agg(owner ORDER BY qid DESC) FILTER (WHERE owner IS NOT NULL))[1] AS owner,
         (array_agg(machine ORDER BY qid DESC) FILTER (WHERE machine IS NOT NULL))[1] AS machine
  FROM verdicts GROUP BY id
), labels AS (
  SELECT i.model, v.owner,
         CASE WHEN v.owner IS NULL OR v.owner = v.machine THEN v.machine END AS machine
  FROM selected i LEFT JOIN newest v ON v.id = i.id
)
SELECT model, count(*),
       count(*) FILTER (WHERE owner = 'keep'), count(*) FILTER (WHERE owner = 'reject'),
       count(*) FILTER (WHERE machine = 'keep'), count(*) FILTER (WHERE machine = 'reject'),
       count(*) FILTER (WHERE machine = 'duplicate')
FROM labels WHERE model IS NOT NULL GROUP BY model ORDER BY model
"""  # noqa: S608 — constant fragments only; every value is bound
_ARGS = {
    "since": PRIMARY_SWAP,
    "applied": APPLIED_NOTE,
    "winners": [WINNER_STAMP_KIND, "triage_keep"],
}


def _query(conn: psycopg.Connection, prefix: str = "") -> list[tuple[Any, ...]]:
    """Run the query with one pass over the queue. Postgres expects one item where thousands
    match, so left to itself it looks into the queue again for every item."""
    conn.execute("SET LOCAL enable_nestloop = off")
    return conn.execute(prefix + _SQL, _ARGS).fetchall()


def _rates(keep: int, reject: int) -> dict[str, Any]:
    judged = keep + reject
    return {
        "keep": keep,
        "reject": reject,
        "keep_rate": keep / judged if judged else None,
        "reject_rate": reject / judged if judged else None,
    }


def by_model() -> list[dict[str, Any]]:
    """Per extractor: its sole finds, and their verdicts under ``owner`` and ``machine``.

    ``owner`` counts items a person promoted or rejected. ``machine`` counts the stored
    triage verdicts, open or applied, also those a person applied in bulk
    (``kb review apply-triage``, ``kb review bulk --suggested-rejects``); one that a person
    contradicted, dismissed or undid is left out. An item can be in both. Rates are of keep
    and reject only; duplicates and items without a verdict stay outside.

    Not recoverable: a rejection applied in bulk before 2026-12-23 carries no mark and
    counts as the owner's.
    """
    scope.require_owner("ensemble retrospective")
    with _read_only() as conn:
        rows = _query(conn)
    return [
        {
            "model": r[0],
            "items": r[1],
            "owner": _rates(*r[2:4]),
            "machine": {**_rates(*r[4:6]), "duplicate": r[6]},
        }
        for r in rows
    ]
