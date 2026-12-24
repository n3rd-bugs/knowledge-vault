"""kbcore.doc_revisions — the KB shows of a repository document what git has now.

The scan calls :func:`supersede_doc_refresh` for each document it stores again, and the nightly
sweep takes the pairs that coexist all the same from :func:`same_uri_active_pairs`. A text that
the KB has seen before stores nothing, so the scan asks :func:`shows_another_text` when a change
was taken back. When everything is stored, :func:`hide_gone` hides the documents that are gone,
and :func:`show_again` shows those that are back.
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
    """Whether the newest text that the KB has of this document is another one, and this one is
    not shown beside it (with the refresh switched off, two of them can be)."""
    with connect() as conn:
        revisions = conn.execute(
            "SELECT i.body = %s, i.status = 'active' FROM items i "
            "JOIN sources s ON s.id = i.source_id "
            "WHERE s.kind = 'git' AND s.uri = %s AND i.project = %s ORDER BY i.id DESC",
            (scrub(normalize(text))[0], uri, project),
        ).fetchall()
    return bool(revisions) and not revisions[0][0] and (True, True) not in revisions


def hide_gone(project: str, repo: str, here: set[str]) -> list[int]:
    """Archive the documents of the folder ``repo`` whose :func:`address` is not in ``here``,
    those that git has. Returns their ids; a status flip.

    A branch without the documents hides them until the next scan of one that has them. A
    repository without any document is more likely a broken one: nothing happens."""
    if not here:
        return []
    with connect() as conn:
        shown = conn.execute(
            "SELECT i.id, s.uri FROM items i JOIN sources s ON s.id = i.source_id "
            "WHERE s.kind = 'git' AND i.project = %s AND i.status = 'active' "
            "AND (starts_with(s.uri, %s) OR starts_with(s.uri, %s)) ORDER BY i.id",
            (project, f"{repo}:", f"{repo}/"),
        ).fetchall()
    stored = {scrub(uri)[0] for uri in here}
    return [id_ for id_, uri in shown if uri not in stored and archive_item(id_, reason=GONE)]


def show_again(project: str, here: set[str]) -> list[int]:
    """Show the documents of these addresses that :func:`hide_gone` hid. Returns their ids."""
    with transaction() as conn:
        rows = conn.execute(
            """
            WITH newest AS (
                SELECT DISTINCT ON (s.uri) i.id, i.meta->'archived'->>'reason' AS reason
                FROM items i JOIN sources s ON s.id = i.source_id
                WHERE s.kind = 'git' AND i.project = %s AND s.uri = ANY(%s)
                ORDER BY s.uri, i.status = 'active' DESC, i.id DESC
            )
            UPDATE items i SET status = 'active', updated_at = now(), meta = meta - 'archived'
            FROM newest n WHERE i.id = n.id AND i.status = 'archived' AND n.reason = %s
            RETURNING i.id
            """,
            (project, [scrub(uri)[0] for uri in here], GONE),
        ).fetchall()
    return [id_ for (id_,) in rows]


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
