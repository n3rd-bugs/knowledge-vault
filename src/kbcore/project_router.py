"""kbcore.project_router — file KB-tooling knowledge under kb-system (audit 2026-07-26).

``flush-session-to-kb.sh`` derives a session's project from ``basename $CWD``, so
knowledge ABOUT the Knowledge Vault's own tooling gets filed under whatever repo
the session happened to run in. The code-grounded audit found ONE fact about the
flush hook scattered across NINE projects, which defeats every project-scoped
search and lets the same tooling gotcha be re-learned indefinitely.

:func:`route_project` re-files a SINGLE ITEM (never the whole session — a session
in ``sungrow`` legitimately yields both hook knowledge and domain knowledge) when
its code anchor, title, or body references the KB's own tooling surface. The
caller stamps ``meta.rerouted_from`` with the original project so the reroute is
auditable and reversible. String matching and settings — no LLM, no DB.

WHO SENT IT DECIDES. The drain runs as the owner, but the text is the sender's, and one
word such as ``src/kbcore`` would place a note where the sessions that maintain this
server look first. So an item moves only if :func:`may_place` trusts its sender; any
other stays where it is and carries ``meta.kb_tooling``.
"""

from __future__ import annotations

import logging
from typing import Any

from kbcore import project_groups, scope
from kbcore.errors import InvalidOperation

logger = logging.getLogger("kbcore.project_router")

# Reserved home for KB-system knowledge (kbcore.ingest_queue.RESERVED_PROJECTS): a remote
# submission may not name it (ingest_queue.enqueue), a trusted sender's item may move there.
KB_TOOLING_PROJECT = "kb-system"

# Surfaces that make an item KB-tooling knowledge. Session-hook assets first
# (the audited scatter), then the KB repo's own package paths.
TOOLING_MARKERS: tuple[str, ...] = (
    "~/.claude/hooks",
    "kb-session-flush",
    "flush-session-to-kb.sh",
    "kb-session-brief.sh",
    "kb-mcp-call.sh",
    "kb-flush.env",
    "kb_setup",
    "src/kbcore",
    "src/kbmcp",
    "src/kbweb",
    "src/kbworker",
)


def tooling_marker(*parts: str | None) -> str | None:
    """The first tooling marker present in ``parts`` (case-insensitive), or None."""
    haystack = " ".join(p for p in parts if p).lower()
    if not haystack:
        return None
    for marker in TOOLING_MARKERS:
        if marker in haystack:
            return marker
    return None


def may_place(sender: str | None) -> bool:
    """Whether text that ``sender`` submitted may put an item into ``kb-system``: the owner,
    and a machine token (``<project>@<machine>``) of a project that shares a group with it in
    ``KB_PROJECT_GROUPS``. An unknown sender may not."""
    if sender == scope.OWNER.name:
        return True
    home, at, _machine = (sender or "").partition("@")
    try:
        trusted = {KB_TOOLING_PROJECT} | project_groups.siblings(KB_TOOLING_PROJECT)
    except InvalidOperation as err:  # a malformed list must not stop the drain
        logger.error("KB_PROJECT_GROUPS is malformed, so it trusts no sender: %s", err)
        return False
    return bool(at) and home in trusted


def about_tooling(
    project: str, *, title: str, body: str, code_ref: dict[str, Any] | None = None
) -> bool:
    """The item is about the KB's own tooling and not filed under ``kb-system`` yet."""
    ref_path = str((code_ref or {}).get("path") or "")
    return project != KB_TOOLING_PROJECT and bool(tooling_marker(ref_path, title, body))


def route_project(
    project: str,
    *,
    title: str,
    body: str,
    code_ref: dict[str, Any] | None = None,
    sender: str | None = None,
) -> tuple[str, str | None]:
    """``(project, rerouted_from)`` for one extracted item.

    Returns the ORIGINAL project and ``None`` unless the item is about the KB
    tooling and :func:`may_place` trusts its ``sender``, in which case it returns
    ``(KB_TOOLING_PROJECT, original)``. An item already filed under ``kb-system``
    is never touched (nothing to reroute).
    """
    about = about_tooling(project, title=title, body=body, code_ref=code_ref)
    if about and may_place(sender):
        return KB_TOOLING_PROJECT, project
    return project, None
