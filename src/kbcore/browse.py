"""kbcore.browse — READ-ONLY browse queries for the web UI (and future CLI use).

Everything here is scope-gated (public-only allow-list AND per-principal grants):
withheld rows are simply absent from results — never an error, never an id echo —
so these functions leak no existence signal. No writes live here.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from kbcore import read_mask, scope
from kbcore.db import connect
from kbcore.item_links import UNAPPROVED_WEB_SAVE, WITHHELD
from kbcore.models import ItemRef


def _gate(column: str) -> tuple[str, list[Any]]:
    """AND-prefixed visibility gate for a WHERE clause + its params, or ('', [])."""
    frag, params = scope.project_predicate(column)
    return (f"AND {frag}" if frag else "", params)


@read_mask.masked
def item_refs(ids: Sequence[int]) -> dict[int, ItemRef]:
    """Light refs (title/type/status/project/trust) for a set of item ids, in one query.

    Withheld (non-public) or missing ids are absent from the dict — callers
    render a neutral fallback ("id N") without learning which case it was. A web save
    that the owner has not approved comes without its title (kbcore.item_links).
    """
    unique = sorted({int(i) for i in ids})
    if not unique:
        return {}
    gate, gparams = _gate("o.project")
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT o.id, CASE WHEN {UNAPPROVED_WEB_SAVE} THEN %s ELSE o.title END,
                   o.type, o.status, o.project, COALESCE(s.trust, 'verified')
            FROM items o LEFT JOIN sources s ON s.id = o.source_id
            WHERE o.id = ANY(%s) {gate}
            """,  # noqa: S608 — constant fragments only; values ride params
            (WITHHELD, unique, *gparams),
        ).fetchall()
    return {
        r[0]: ItemRef(item_id=r[0], title=r[1], type=r[2], status=r[3], project=r[4], trust=r[5])
        for r in rows
    }


def touched(done: str, *ids: int) -> str:
    """A write's reply names each item and its trust. A wrong
    id, or a title that still states the old claim, is seen at once that way."""
    refs = sorted(item_refs(ids).items())
    return "\n".join(
        [done, *(f"  {i}: {r.title} ({r.type}, {r.project}, {r.trust})" for i, r in refs)]
    )


@read_mask.masked
def list_tags(project: str | None = None, limit: int = 100) -> list[tuple[str, int]]:
    """Most-used tags over ACTIVE items, optionally within one project."""
    limit = max(1, min(int(limit), 500))
    where = "WHERE status = 'active'"
    params: list[object] = []
    if project:
        where += " AND project = %s"
        params.append(project)
    gate, gparams = _gate("project")
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT tag, count(*) AS n
            FROM items, unnest(tags) AS tag
            {where} {gate}
            GROUP BY tag ORDER BY n DESC, tag LIMIT %s
            """,  # noqa: S608 — where/gate are constant fragments; values ride params
            (*params, *gparams, limit),
        ).fetchall()
    return [(r[0], r[1]) for r in rows]


@read_mask.masked
def items_with_tag(tag: str, project: str | None = None, limit: int = 200) -> list[ItemRef]:
    """Items carrying ``tag`` (active first, newest first), public-scope-gated."""
    limit = max(1, min(int(limit), 500))
    where = "WHERE %s = ANY(i.tags)"
    params: list[object] = [tag]
    if project:
        where += " AND i.project = %s"
        params.append(project)
    gate, gparams = _gate("i.project")
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT i.id, i.title, i.type, i.status, COALESCE(s.trust, 'verified')
            FROM items i LEFT JOIN sources s ON s.id = i.source_id
            {where} {gate}
            ORDER BY (i.status = 'active') DESC, i.created_at DESC
            LIMIT %s
            """,  # noqa: S608 — where/gate are constant fragments; values ride params
            (*params, *gparams, limit),
        ).fetchall()
    return [ItemRef(item_id=r[0], title=r[1], type=r[2], status=r[3], trust=r[4]) for r in rows]
