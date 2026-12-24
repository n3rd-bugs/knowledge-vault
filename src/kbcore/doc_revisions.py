"""kbcore.doc_revisions — the KB shows of a repository document what git has now.

The scan calls :func:`supersede_doc_refresh` for each document it stores again, and the nightly
sweep takes the pairs that coexist all the same from :func:`same_uri_active_pairs`. A text that
the KB has seen before stores nothing, so the scan asks :func:`shows_another_text` when a change
was taken back. When everything is stored, :func:`hide_gone` hides the documents that are gone,
and :func:`show_again` shows those that are back.

The night folds a note into another one that says the same (``kbworker.dedupe``). When that one
leaves search, :func:`show_again` and :func:`show_saved_notes` bring the folded one back.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

import psycopg

from kbcore.config import settings
from kbcore.consolidation import another_fact, documents_among
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.graph import similar
from kbcore.ingest import normalize
from kbcore.items import archive_item
from kbcore.review_moot import reopen_unmooted_in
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
    """Show the documents of these addresses, those that git has, that nobody can see although
    nobody decided so. Returns their ids; a status flip.

    :func:`hide_gone` hid one that is back, or the night folded it into a note that has left
    search since or says something else now. What the owner archived or replaced stays hidden."""
    with transaction() as conn:
        newest = conn.execute(
            """
            SELECT DISTINCT ON (s.uri) i.id, i.status, i.meta->'archived'->>'reason'
            FROM items i JOIN sources s ON s.id = i.source_id
            WHERE s.kind = 'git' AND i.project = %s AND s.uri = ANY(%s)
            ORDER BY s.uri, i.status = 'active' DESC, i.id DESC
            """,
            (project, [scrub(uri)[0] for uri in here]),
        ).fetchall()
        back = _show(conn, [id_ for id_, *why in newest if why == ["archived", GONE]])
        folded = [id_ for id_, status, _reason in newest if status == "duplicate"]
        visible = _ends(conn, folded)
    return back + _unfold(id_ for id_ in folded if not visible.get(id_))


def show_saved_notes(project: str, followed: set[str]) -> list[int]:
    """Show the notes again that somebody saved and the night folded into a document that is
    gone now. Returns their ids. What a model read out of a session stays hidden with it.

    The newest text of a document counts as a saved note too, unless its folder is one of
    ``followed``: those are read every day, and :func:`show_again` knows what git has."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT i.id FROM items i JOIN sources s ON s.id = i.source_id
            WHERE i.project = %(project)s AND i.status = 'duplicate' AND CASE s.kind
                WHEN 'session' THEN s.trust = 'verified'
                WHEN 'git' THEN i.id IN (
                    SELECT max(n.id) FROM items n JOIN sources t ON t.id = n.source_id
                    WHERE n.project = %(project)s AND t.kind = 'git' GROUP BY t.uri
                ) AND NOT EXISTS (
                    SELECT 1 FROM unnest(%(followed)s::text[]) AS f(repo)
                    WHERE starts_with(s.uri, f.repo || ':') OR starts_with(s.uri, f.repo || '/')
                )
                ELSE TRUE
            END
            """,
            {"project": project, "followed": sorted(followed)},
        ).fetchall()
        visible = _ends(conn, [id_ for (id_,) in rows], follow_edits=True)
    return _unfold(id_ for id_, at_a_visible_note in visible.items() if not at_a_visible_note)


def _ends(
    conn: psycopg.Connection, folded: list[int], *, follow_edits: bool = False
) -> dict[int, bool]:
    """Where a chain of folded notes ends: True at a visible one, False at a document that
    :func:`hide_gone` hid. No entry: at one that was replaced, or archived for another reason.

    With ``follow_edits`` the next text of a document takes the place of the one before it."""
    rows = conn.execute(
        """
        WITH RECURSIVE chain(start, id) AS (
            SELECT id, id FROM unnest(%(folded)s::bigint[]) AS f(id)
            UNION  -- not ALL: a ring ends here too
            SELECT c.start, CASE WHEN i.status = 'duplicate' THEN (
                SELECT r.dst_id FROM relations r
                WHERE r.src_kind = 'item' AND r.src_id = i.id
                  AND r.rel = 'derived_from' AND r.dst_kind = 'item'
                ORDER BY r.id DESC LIMIT 1
            ) ELSE (
                SELECT n.id FROM items n JOIN sources t ON t.id = n.source_id
                WHERE n.id = i.superseded_by AND t.kind = 'git' AND t.uri = s.uri
            ) END
            FROM chain c JOIN items i ON i.id = c.id LEFT JOIN sources s ON s.id = i.source_id
            WHERE i.status = 'duplicate'
               OR %(follow_edits)s AND i.status = 'superseded' AND s.kind = 'git'
        )
        SELECT c.start, i.status = 'active' FROM chain c JOIN items i ON i.id = c.id
        WHERE i.status = 'active'
           OR i.status = 'archived' AND i.meta->'archived'->>'reason' = %(gone)s
        """,
        {"folded": folded, "follow_edits": follow_edits, "gone": GONE},
    ).fetchall()
    return dict(rows)


def _unfold(folded: Iterable[int]) -> list[int]:
    """Show these notes, whose original nobody can see any more, and return their ids.

    One that a visible note still resembles is folded into that instead. The night would fold
    the two again and keep the older one: so what was just edited or corrected would give way
    to an old copy of the text before. Two documents with another number both stay, as at night."""
    shown: list[int] = []
    for id_ in sorted(folded):
        twin = next(
            (
                hit.item_id
                for hit in similar(id_, same_project=True)
                if hit.score >= settings.kb_dup_threshold
                and hit.trust == "verified"
                and hit.type not in ("summary", "report")  # the night leaves these out
                and not _git_has_both(id_, hit.item_id)
            ),
            None,
        )
        with transaction() as conn:
            if twin is None:
                shown += _show(conn, [id_])
                continue
            conn.execute(
                "INSERT INTO relations (project, src_kind, src_id, rel, dst_kind, dst_id) "
                "SELECT project, 'item', id, 'derived_from', 'item', %s FROM items WHERE id = %s "
                "ON CONFLICT DO NOTHING",
                (twin, id_),
            )
    return shown


def _git_has_both(a_id: int, b_id: int) -> bool:
    return len(documents_among([a_id, b_id])) == 2 and another_fact(a_id, b_id)


def _show(conn: psycopg.Connection, ids: list[int]) -> list[int]:
    rows = conn.execute(
        "UPDATE items SET status = 'active', updated_at = now(), meta = meta - 'archived' "
        "WHERE id = ANY(%s) AND status IN ('archived', 'duplicate') RETURNING id",
        (ids,),
    ).fetchall()
    shown = [id_ for (id_,) in rows]
    reopen_unmooted_in(conn, shown)
    return shown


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
