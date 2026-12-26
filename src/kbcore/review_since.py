"""kbcore.review_since — what changed since the last report without the owner being asked.

One call of an MCP review tool can promote a whole project, and the evidence pass retires one
side of a contradiction on its own. The morning push tells the owner about both. The figures
are read back from the stamps on the review rows, not kept in memory: a pass that is cut before
its push, by a power failure for example, leaves them to the next one.

What a session saves as verified in the first place is not counted; it carries its own date.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from kbcore import scope
from kbcore.db import connect
from kbcore.review_recency import RESOLVED_KIND

#: ``review_queue.detail`` key of the stamp ``{at, by}``.
STAMP_KEY = "promoted"


def stamp() -> dict[str, Any]:
    """What :func:`kbcore.review.promote` writes into the row it closes."""
    return {STAMP_KEY: {"at": datetime.now(UTC).isoformat(), "by": scope.sign_in()}}


def promotions(since: datetime | None) -> dict[str, int]:
    """How many items were promoted after ``since`` (None: ever), per sign-in. Read-only."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT p->>'by', count(DISTINCT item_id)
            FROM review_queue, LATERAL (SELECT detail->%(key)s AS p) stamp
            WHERE resolved AND p IS NOT NULL
              AND (%(since)s::timestamptz IS NULL OR (p->>'at')::timestamptz > %(since)s)
            GROUP BY 1 ORDER BY 1
            """,
            {"key": STAMP_KEY, "since": since},
        ).fetchall()
    return {str(by): int(n) for by, n in rows}


def resolved_pairs(since: datetime | None) -> list[list[int]]:
    """``[kept, retired]`` for each pair that evidence alone settled after ``since`` (None:
    ever), oldest first, without those the owner took back. Read-only."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT (r->>'keep')::bigint, (r->>'retire')::bigint
            FROM review_queue, LATERAL (SELECT detail->'auto_resolution' AS r) stamp
            WHERE resolved AND r->>'kind' = %(kind)s AND r->>'undone_at' IS NULL
              AND (%(since)s::timestamptz IS NULL OR (r->>'at')::timestamptz > %(since)s)
            ORDER BY (r->>'at')::timestamptz, id
            """,
            {"kind": RESOLVED_KIND, "since": since},
        ).fetchall()
    return [list(pair) for pair in rows]


def unverified_replacements(since: datetime | None) -> list[list[int]]:
    """Pairs of verified old item and unverified replacement. A link alone retires nothing."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT r.dst_id, r.src_id
            FROM relations r
            JOIN items old ON old.id = r.dst_id AND old.superseded_by = r.src_id
            JOIN items replacement ON replacement.id = r.src_id
            LEFT JOIN sources original ON original.id = old.source_id
            JOIN sources current_source ON current_source.id = replacement.source_id
            WHERE r.rel = 'supersedes' AND r.src_kind = 'item' AND r.dst_kind = 'item'
              AND COALESCE(original.trust, 'verified') = 'verified'
              AND current_source.trust = 'unverified'
              AND (%(since)s::timestamptz IS NULL OR r.created_at > %(since)s)
            ORDER BY r.created_at, r.id
            """,
            {"since": since},
        ).fetchall()
    return [list(pair) for pair in rows]
