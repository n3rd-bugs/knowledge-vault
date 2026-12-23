"""kbcore.retired — what to say about an item that is no longer current.

Correcting, promoting or rejecting such an item would report success and change nothing that
search serves: the copy a duplicate was folded into keeps its text, and a replaced item only
turns into an archived one. So those calls refuse, and name the item to act on instead. Only
the correction of a duplicate whose copies are all gone goes through: it brings the fact back.
"""

from __future__ import annotations

import psycopg

from kbcore import scope


def successor(conn: psycopg.Connection, item_id: int) -> int | None:
    """The ACTIVE item that took over from a retired one: what replaced it, or the copy a
    duplicate was folded into, followed to the end of the chain. None when there is none, or
    when this request cannot read it."""
    row = conn.execute(
        """
        WITH RECURSIVE chain(id) AS (
            SELECT %(id)s::bigint
            UNION  -- not ALL: a ring of retired items ends here too
            SELECT COALESCE(i.superseded_by, CASE WHEN i.status = 'duplicate' THEN (
                       SELECT r.dst_id FROM relations r
                       WHERE r.src_kind = 'item' AND r.src_id = i.id
                         AND r.rel = 'derived_from' AND r.dst_kind = 'item'
                       ORDER BY r.id DESC LIMIT 1) END)
            FROM chain c JOIN items i ON i.id = c.id
            WHERE i.status <> 'active'
        )
        SELECT i.id FROM chain c JOIN items i ON i.id = c.id
        WHERE i.status = 'active' AND i.id <> %(id)s
        """,
        {"id": item_id},
    ).fetchone()
    return row[0] if row and scope.readable_item_ids(conn, [row[0]]) else None


def describe(conn: psycopg.Connection, item_id: int, state: str) -> str:
    """``item 12 is superseded; item 34 took over``, or only the first half of it."""
    heir = successor(conn, item_id)
    state = "a duplicate" if state == "duplicate" else state
    return f"item {item_id} is {state}" + (f"; item {heir} took over" if heir else "")
