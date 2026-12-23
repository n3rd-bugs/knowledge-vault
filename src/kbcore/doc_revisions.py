"""kbcore.doc_revisions — a newer revision of a repository document replaces the older one.

Split from :mod:`kbcore.supersede` (300-line ratchet); nothing else changed. The scan calls
:func:`supersede_doc_refresh` for each document it stores again, and the nightly sweep takes
the pairs that coexist all the same from :func:`same_uri_active_pairs`.
"""

from __future__ import annotations

import logging

from kbcore.db import connect
from kbcore.errors import InvalidOperation, NotFound
from kbcore.supersede import supersede

logger = logging.getLogger("kbcore.doc_revisions")


def supersede_doc_refresh(new_item_id: int) -> list[int]:
    """Supersede ALL prior ACTIVE items sharing the new item's source ``(kind, uri)``.

    A re-ingested changed document (same source uri, new content hash) is a
    NEWER REVISION, not competing knowledge — the repo owner already "disposed"
    by committing the change, so mirroring git history here is V4-compatible
    (owner decision, 2026-07). Returns the superseded ids ([] when the doc is
    new or the predecessors are already non-active). Per-predecessor isolation:
    one failure logs and the rest proceed.
    """
    with connect() as conn:
        src = conn.execute(
            """
            SELECT i.project, s.kind, s.uri FROM items i
            JOIN sources s ON s.id = i.source_id
            WHERE i.id = %s
            """,
            (new_item_id,),
        ).fetchone()
        if src is None or not src[2]:
            return []  # no source uri to key on (manual/chat items)
        project, kind, uri = src
        olds = conn.execute(
            """
            SELECT i.id FROM items i
            JOIN sources s ON s.id = i.source_id
            WHERE s.kind = %s AND s.uri = %s AND i.project = %s
              AND i.status = 'active' AND i.id <> %s
            ORDER BY i.id
            """,
            (kind, uri, project, new_item_id),
        ).fetchall()

    superseded: list[int] = []
    for (old_id,) in olds:
        try:
            supersede(old_id, new_item_id=new_item_id, reason=f"auto: newer revision of {uri}")
            superseded.append(old_id)
        except (InvalidOperation, NotFound):  # raced/already superseded — fine
            logger.info("doc-refresh: item %s already resolved; skipping", old_id)
    return superseded


def same_uri_active_pairs(project: str) -> list[tuple[int, int]]:
    """(stale_id, newest_id) pairs of ACTIVE git-doc items sharing a source uri.

    Backlog finder for the nightly doc-refresh sweep: any documents whose
    revisions still coexist (scanned before the scan-time hook existed, or with
    the flag off) — the newest item per (kind, uri) survives, every other
    active revision pairs with it.
    """
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT s.uri, array_agg(i.id ORDER BY i.created_at, i.id) AS ids
            FROM items i JOIN sources s ON s.id = i.source_id
            WHERE i.project = %s AND i.status = 'active' AND s.kind = 'git'
              AND s.uri <> ''
            GROUP BY s.kind, s.uri
            HAVING count(*) > 1
            ORDER BY s.uri
            """,
            (project,),
        ).fetchall()
    pairs: list[tuple[int, int]] = []
    for _uri, ids in rows:
        newest = ids[-1]
        pairs.extend((stale, newest) for stale in ids[:-1])
    return pairs
