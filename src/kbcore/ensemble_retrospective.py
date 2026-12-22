"""Read-only retrospective of single-model extractions and their review labels."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from kbcore import scope
from kbcore.bench_pairs import _read_only
from kbcore.triage_sql import sql_triage_field

# The primary model changed on October 26; earlier labels are not comparable.
PRIMARY_SWAP = datetime(2026, 10, 26, tzinfo=UTC)
_ACTION = sql_triage_field("action")


def by_model() -> list[dict[str, Any]]:
    """Count items and binary reviewed verdicts, preferring explicit item resolutions.

    Manual promote/reject leave no resolution stamp: resolved extraction rows together
    with verified source trust or archived status are the available evidence. Other
    resolutions and non-binary triage actions remain unlabelled.
    """
    scope.require_owner("ensemble retrospective")
    with _read_only() as conn:
        rows = conn.execute(
            f"""
            WITH selected AS (
              SELECT i.id, i.meta->'extraction_pipeline'->'found_by'->>0 AS model,
                     i.status, s.trust
              FROM items i LEFT JOIN sources s ON s.id = i.source_id
              WHERE i.created_at >= %s
                AND jsonb_typeof(i.meta->'extraction_pipeline'->'found_by') = 'array'
                AND jsonb_array_length(CASE
                  WHEN jsonb_typeof(i.meta->'extraction_pipeline'->'found_by') = 'array'
                  THEN i.meta->'extraction_pipeline'->'found_by' ELSE '[]'::jsonb END) = 1
            ), labels AS (
              SELECT i.id, i.model, verdict.action
              FROM selected i LEFT JOIN LATERAL (
                SELECT CASE
                  WHEN rq.resolved AND rq.detail->'auto_resolution' IS NULL
                       AND i.trust = 'verified' THEN 'keep'
                  WHEN rq.resolved AND rq.detail->'auto_resolution' IS NULL
                       AND i.status = 'archived' THEN 'reject'
                  WHEN {_ACTION} IN ('keep', 'reject')
                       THEN {_ACTION}
                END AS action
                FROM review_queue rq WHERE rq.item_id = i.id AND rq.reason = 'unverified_extraction'
                ORDER BY (rq.resolved AND rq.detail->'auto_resolution' IS NULL AND
                          (i.trust = 'verified' OR i.status = 'archived')) DESC NULLS LAST,
                         rq.id DESC
                LIMIT 1
              ) verdict ON true
            )
            SELECT model, count(*), count(*) FILTER (WHERE action = 'keep'),
                   count(*) FILTER (WHERE action = 'reject')
            FROM labels WHERE model IS NOT NULL GROUP BY model ORDER BY model
            """,
            (PRIMARY_SWAP,),
        ).fetchall()
    return [
        {
            "model": model,
            "items": total,
            "keep": keep,
            "reject": reject,
            "keep_rate": keep / (keep + reject) if keep + reject else None,
            "reject_rate": reject / (keep + reject) if keep + reject else None,
        }
        for model, total, keep, reject in rows
    ]
