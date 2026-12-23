"""kbcore.item_links — what one item is linked to, and what of it a reader is shown (PLAN.md §5.5).

Tags and code anchors make relations too, to entities, which are numbered apart from items. And
every refresh of a topic summary links it to all its sources. Printed as bare numbers, these
hid the few links that people and judges had made, and an entity's number read like an item's.
REST gets every relation, with what the other end is; kb_get and the item page get :func:`shown`.
"""

from __future__ import annotations

import psycopg

from kbcore import scope
from kbcore.models import Relation

# The typed links, most telling first. Whatever else joins two items comes after them.
_ORDER = (
    "supersedes",
    "contradicts",
    "fixes",
    "alternative_to",
    "depends_on",
    "implements",
    "part_of",
    "mentions",
)

# A web save stays out of search until the owner promotes it (kbcore.web_write), and nothing else
# verifies it. Who reads one item did not ask for its neighbours, so they must not carry the words
# of such a save into a session: not while it waits, and not because it was rejected or replaced.
# The status comes first to spare most reads the look into the queue: an active one was promoted.
_UNAPPROVED_WEB_SAVE = (
    "o.status <> 'active' AND s.trust = 'unverified' AND o.id IN "
    "(SELECT item_id FROM review_queue WHERE reason = 'web_contribution')"
)
WITHHELD = "(title withheld: a web save that the owner has not approved)"


def read(conn: psycopg.Connection, item_id: int) -> list[Relation]:
    """Every relation of ``item_id``, oldest first.

    One whose OTHER end is an item in a project this request cannot read is dropped: a visible
    item's list would otherwise name a withheld item (an oracle). Entity ends are kept. A web
    save that the owner has not approved comes without its title.
    """
    hidden, params = scope.hidden_predicate_named("o.project")
    where = f"WHERE o.id IS NULL OR NOT ({hidden})" if hidden else ""
    rows = conn.execute(
        f"""
        SELECT r.src_id, r.rel, r.dst_id, r.direction, r.other_kind, o.type,
               CASE WHEN {_UNAPPROVED_WEB_SAVE} THEN NULL ELSE o.title END, o.status,
               CASE WHEN o.id IS NOT NULL THEN COALESCE(s.trust, 'verified') END
        FROM (
            SELECT id, src_id, rel, dst_id, 'out' AS direction,
                   dst_kind AS other_kind, dst_id AS other_id
            FROM relations WHERE src_kind = 'item' AND src_id = %(id)s
            UNION ALL
            SELECT id, src_id, rel, dst_id, 'in', src_kind, src_id
            FROM relations WHERE dst_kind = 'item' AND dst_id = %(id)s
                             AND NOT (src_kind = 'item' AND src_id = %(id)s)
        ) r
        LEFT JOIN items o ON r.other_kind = 'item' AND o.id = r.other_id
        LEFT JOIN sources s ON s.id = o.source_id
        {where}
        ORDER BY r.id
        """,  # noqa: S608 — only constant fragments are put in; values ride params
        {"id": item_id, **params},
    ).fetchall()
    return [
        Relation(
            src_id=src,
            rel=rel,
            dst_id=dst,
            direction=direction,
            other_kind=kind,
            other_type=type_,
            other_title=title,
            other_status=status,
            other_trust=trust,
        )
        for src, rel, dst, direction, kind, type_, title, status, trust in rows
    ]


def shown(relations: list[Relation]) -> tuple[list[Relation], int]:
    """``(links, summaries)``: the links to other items, typed ones first, and how many topic
    summaries in use were made from this item.

    Left out: relations to entities, which repeat the tags and the code anchor, and incoming
    ``derived_from`` links of items no longer in use (replaced summaries, marked duplicates).
    What this item itself was made from stays, also when it is no longer in use. Where a title
    was withheld, :data:`WITHHELD` stands in its place.
    """
    links: list[Relation] = []
    summaries = 0
    for r in relations:
        if r.other_kind != "item" or r.other_status is None:
            continue
        if r.rel == "derived_from" and r.direction == "in":
            if r.other_status != "active":
                continue
            if r.other_type == "summary":
                summaries += 1
                continue
        if r.other_title is None:
            r = r.model_copy(update={"other_title": WITHHELD})
        links.append(r)
    links.sort(key=lambda r: _ORDER.index(r.rel) if r.rel in _ORDER else len(_ORDER))
    return links, summaries
