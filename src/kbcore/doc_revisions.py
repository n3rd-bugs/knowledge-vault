"""kbcore.doc_revisions — the KB shows of a repository document what git has now.

The scan calls :func:`supersede_doc_refresh` for each document it stores again, and the nightly
sweep takes the pairs that coexist all the same from :func:`same_uri_active_pairs`. A text that
the KB has seen before stores nothing, so the scan asks :func:`shows_another_text` when a change
was taken back. :func:`follow_git` hides the documents that are gone.
"""

from __future__ import annotations

import logging

from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.ingest import normalize
from kbcore.items import archive_item
from kbcore.scrub import scrub
from kbcore.supersede import supersede

logger = logging.getLogger("kbcore.doc_revisions")

#: ``meta.archived.reason`` of a document that its repository no longer has. Only these come
#: back by themselves; one that the owner archived, or that nobody read, stays where it is.
GONE = "auto: no longer in git"


def address(repo: str, path: str) -> str:
    """The address of a document: ``repo:path``, with ``repo`` the name of the folder.

    In a folder named service-token that reads like a setting with its secret, and the filter
    would leave one address for all documents. There it is ``repo/path``."""
    usual, other = f"{repo}:{path}", f"{repo}/{path}"
    return other if scrub(usual)[0] != usual and scrub(other)[0] == other else usual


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


def shows_another_text(project: str, uri: str, text: str) -> bool:
    """Whether the KB shows a text of this document, and not this one."""
    with connect() as conn:
        shown = conn.execute(
            "SELECT i.body FROM items i JOIN sources s ON s.id = i.source_id "
            "WHERE s.kind = 'git' AND s.uri = %s AND i.project = %s AND i.status = 'active'",
            (uri, project),
        ).fetchall()
    return bool(shown) and scrub(normalize(text))[0] not in {body for (body,) in shown}


def follow_git(project: str, repo: str, tracked: set[str]) -> tuple[list[int], list[int]]:
    """Archive the documents of ``repo`` that are not in ``tracked`` (paths in git), and show
    those again that are back. Returns the ids of both; a status flip each way.

    A branch without the documents hides them until the next scan of one that has them. A
    repository without any document is more likely a broken one: nothing happens."""
    if not tracked:
        return [], []
    with connect() as conn:
        rows = conn.execute(
            "SELECT i.id, s.uri, i.status FROM items i JOIN sources s ON s.id = i.source_id "
            "WHERE s.kind = 'git' AND i.project = %s "
            "AND (starts_with(s.uri, %s) OR starts_with(s.uri, %s)) AND (i.status = 'active' "
            "OR i.status = 'archived' AND i.meta->'archived'->>'reason' = %s) ORDER BY i.id",
            (project, f"{repo}:", f"{repo}/", GONE),
        ).fetchall()
    here = {scrub(address(repo, path))[0] for path in tracked}  # as ingest stores it
    shown = {uri for _id, uri, status in rows if status == "active"}
    gone = [id_ for id_, uri, status in rows if status == "active" and uri not in here]
    for id_ in gone:
        archive_item(id_, reason=GONE)
    newest = {uri: id_ for id_, uri, status in rows if status == "archived"}
    back = [id_ for uri, id_ in newest.items() if uri in here - shown]
    with transaction() as conn:
        conn.execute(
            "UPDATE items SET status = 'active', updated_at = now(), meta = meta - 'archived' "
            "WHERE id = ANY(%s) AND status = 'archived'",
            (back,),
        )
    return gone, back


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
