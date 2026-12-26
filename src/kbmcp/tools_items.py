"""kbmcp.tools_items — kb_get / kb_supersede / kb_link / kb_timeline / kb_projects.

Mechanical move out of :mod:`kbmcp.server` (2026-09-03, review #8 H0), the
second half of the v1 tool block (kb_save / kb_search are in
:mod:`kbmcp.tools_core`; the seven did not fit ONE <=300-line module).
Registered via :func:`register` on the server's ``mcp`` instance, in the
original order and with the original annotations — see tools_core for why the
tools are plain functions here. Every guarantee lives in kbcore (Invariant 2).
"""

from __future__ import annotations

import logging

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from kbcore import browse, graph, items, render
from kbcore import supersede as supersede_mod
from kbcore.errors import KBError, client_text
from kbmcp import ANNOTATIONS_READ, ANNOTATIONS_WRITE, ANNOTATIONS_WRITE_IDEMPOTENT

log = logging.getLogger("kbmcp")


def _wrap(err: Exception) -> ToolError:
    log.exception("tool error")
    return ToolError(client_text(err))


def kb_get(id: int, with_relations: bool = True) -> str:
    """Fetch one item in full: body, tags, code anchor, links, supersession chain."""
    try:
        item = items.get_item(id, with_relations=with_relations)
        items.log_access(id, "mcp.kb_get")
        log.info("kb_get id=%s", id)
        return render.render_item(item)
    except KBError as e:
        raise _wrap(e) from e


def kb_supersede(
    old_id: int,
    reason: str,
    new_body: str | None = None,
    new_item_id: int | None = None,
    title: str | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
) -> str:
    """Replace outdated/wrong knowledge without losing history.

    Use this instead of saving a contradicting note: pass new_body (a corrected
    replacement is created, carrying the old item's tags and code anchor) or
    new_item_id (an existing active item takes over). Always give the reason.
    With new_body the replacement keeps the OLD TITLE unless you pass title: pass
    one whenever the old title states the claim you correct, because search shows
    it first. The reply shows title, project and trust for both items.
    valid_from/valid_to (optional, ISO-8601, new_body path only) set the
    replacement's validity interval instead of inheriting the old item's; when a
    new valid_from is supplied the old fact's still-open window is closed at it.
    """
    try:
        new_id = supersede_mod.supersede(
            old_id,
            new_item_id=new_item_id,
            new_body=new_body,
            title=title,
            reason=reason,
            valid_from=items.parse_instant(valid_from, "valid_from") if valid_from else None,
            valid_to=items.parse_instant(valid_to, "valid_to") if valid_to else None,
        )
        log.info("kb_supersede old=%s new=%s", old_id, new_id)
        return browse.touched(f"item {old_id} superseded by {new_id}", old_id, new_id)
    except KBError as e:
        raise _wrap(e) from e


def kb_link(
    src_item_id: int, rel: str, dst_item_id: int, evidence_item_id: int | None = None
) -> str:
    """Relate two items: fixes (link the fix to its bug!), alternative_to,
    depends_on, part_of, implements, mentions, derived_from, contradicts.

    evidence_item_id (optional) is the id of an item that evidences this
    relation — the schema's evidence anchor (PLAN.md §5.5; the §6 sketch's
    free-text note? param was resolved to this, since relations carry an
    evidence_item column, not prose)."""
    try:
        graph.link(src_item_id, rel, dst_item_id, evidence_item=evidence_item_id)
        log.info("kb_link %s -%s-> %s", src_item_id, rel, dst_item_id)
        done = f"linked {src_item_id} -{rel}-> {dst_item_id}"
        return browse.touched(done, src_item_id, dst_item_id)
    except KBError as e:
        raise _wrap(e) from e


def kb_timeline(
    project: str,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = 50,
    types: list[str] | None = None,
    trust: str | None = None,
) -> str:
    """Chronological item history for a project (superseded included) —
    how did this project's knowledge evolve? Dates as YYYY-MM-DD, both ends
    inclusive. Returns the most recent `limit` items (500 at most) in ascending
    order. Unfiltered, most of them are what a model extracted in the last
    nights. For the project's history pass types, e.g. ["decision", "gotcha"],
    or trust: "verified" or "unverified". Verified means saved by the owner or a session
    using the owner's key, or later confirmed by the owner (no proof a person read it).
    Unverified means nobody confirmed it. An answer of the owner is marked as one."""
    try:
        entries = items.timeline(
            project, from_date=from_date, to_date=to_date, limit=limit, types=types, trust=trust
        )
        log.info("kb_timeline project=%s n=%d", project, len(entries))
        text = render.render_timeline(entries)
        most = max(1, min(limit, items.MAX_TIMELINE_LIMIT))
        if len(entries) == most:
            text += (
                f"\n(showing the most recent {most} — older items may exist; "
                "narrow with dates, types or trust)"
            )
        return text
    except (KBError, ValueError) as e:
        raise _wrap(e) from e


def kb_projects() -> str:
    """Project registry: names, domains, item counts, last activity."""
    return render.render_projects(items.list_projects())


def register(mcp: FastMCP) -> None:
    """Register the five tools with the annotations their decorators carried."""
    mcp.tool(kb_get, annotations=ANNOTATIONS_READ)
    mcp.tool(kb_supersede, annotations=ANNOTATIONS_WRITE)
    mcp.tool(kb_link, annotations=ANNOTATIONS_WRITE_IDEMPOTENT)
    mcp.tool(kb_timeline, annotations=ANNOTATIONS_READ)
    mcp.tool(kb_projects, annotations=ANNOTATIONS_READ)
