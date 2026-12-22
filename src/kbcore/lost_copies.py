"""kbcore.lost_copies — facts of which every copy left search, and the way back.

Two notes can name each other as duplicate. The bulk path archived such rows one by one until
2026-12-23, so both copies were gone: on 2026-08-22 that hit about a hundred facts, two thirds
of which sessions had read. Nothing was deleted, so one copy can come back
(:mod:`kbcore.review_bulk_rejects` is why it cannot happen again).

A group here is every item tied together by "is a duplicate of": the stored triage verdicts,
and the ``derived_from`` edge that a duplicate mark writes. It counts as lost if a person
archived one of its items as a duplicate and no item of it is active, in any project.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import NamedTuple

from psycopg.types.json import Jsonb

from kbcore import cluster_util, consolidation, scope
from kbcore.db import connect, transaction
from kbcore.review_moot import reopen_unmooted_in
from kbcore.triage_sql import sql_triage_field

#: The states a lost copy can be in, and the only ones that :func:`restore` changes.
RETIRED = ("archived", "duplicate")
NEWER = "a newer version replaced it"
NOISE = "one copy was rejected as noise"


class LostCopy(NamedTuple):
    item_id: int
    project: str
    type: str
    title: str
    copies: int  # items of the group in this project
    skip: str | None = None  # why it stays as it is; None = it can come back
    restored: bool = False


def _rows(conn):
    """(edges, items that a person archived as a duplicate, items archived as noise)."""
    verdicts = conn.execute(
        f"""
        SELECT rq.item_id, {sql_triage_field("action")}, {sql_triage_field("dup_of")},
               i.status = 'archived' AND rq.resolved,
               rq.detail->'auto_resolution' IS NULL
        FROM review_queue rq JOIN items i ON i.id = rq.item_id
        WHERE rq.reason = 'unverified_extraction'
          AND {sql_triage_field("action")} IN ('reject_duplicate', 'reject_noise')
        """,  # noqa: S608 — constant triage-SQL fragments
    ).fetchall()
    folded = conn.execute(
        """
        SELECT r.src_id, r.dst_id FROM relations r JOIN items i ON i.id = r.src_id
        WHERE i.status = 'duplicate' AND r.rel = 'derived_from'
          AND r.src_kind = 'item' AND r.dst_kind = 'item'
        """
    ).fetchall()
    edges = [(int(a), int(b)) for a, b in folded]
    by_hand: set[int] = set()
    noise: set[int] = set()
    for item, action, dup_of, archived, unstamped in verdicts:
        if action == "reject_duplicate" and _is_id(dup_of):
            edges.append((item, int(dup_of)))
        if archived and action == "reject_noise":
            noise.add(item)
        elif archived and unstamped:
            by_hand.add(item)
    return edges, by_hand, noise


def _is_id(text: str | None) -> bool:
    return bool(text) and text.isdigit()


def find(project: str | None = None) -> list[LostCopy]:
    """Read-only: for every lost group, the copy per project that should come back.

    The copy is chosen by the nightly dedupe's rule (oldest verified, else oldest). Groups
    that a newer version replaced, or of which one copy was rejected as noise, are listed
    with the reason and stay as they are.
    """
    scope.require_owner("lost copies")
    with connect() as conn:
        edges, by_hand, noise = _rows(conn)
        groups = [g for g in cluster_util.clusters(edges) if g & by_hand]
        ids = sorted(set().union(*groups)) if groups else []
        info = {
            int(r[0]): (r[1], r[2], r[3], r[4])
            for r in conn.execute(
                "SELECT id, status, project, type, title FROM items WHERE id = ANY(%s)", (ids,)
            ).fetchall()
        }
    ranks = consolidation.item_ranks(ids)
    out: list[LostCopy] = []
    for group in groups:
        members = [i for i in group if i in info]
        states = {info[i][0] for i in members}
        if "active" in states:
            continue
        skip = NEWER if "superseded" in states else NOISE if group & noise else None
        homes: dict[str, list[int]] = {}
        for i in members:
            if info[i][0] in RETIRED:
                homes.setdefault(info[i][1], []).append(i)
        for home, copies in sorted(homes.items()):
            if project is not None and home != project:
                continue
            best = min(copies, key=lambda i: ranks[i])
            out.append(LostCopy(best, home, info[best][2], info[best][3], len(copies), skip))
    return sorted(out, key=lambda c: (c.skip or "", c.project, c.item_id))


def restore(copies: list[LostCopy]) -> list[LostCopy]:
    """Bring the given copies back to ``active``, one transaction each.

    A status flip and nothing else (Invariants 1 and 5): the item stays unverified, its review
    row stays closed and carries ``restored``. An item that changed since :func:`find` is
    left alone.
    """
    scope.require_owner("lost copies")
    stamp = Jsonb({"restored": {"at": datetime.now(UTC).isoformat(), "reason": "no copy was left"}})
    done: list[LostCopy] = []
    for copy in copies:
        if copy.skip is not None:
            done.append(copy)
            continue
        with transaction() as conn:
            row = conn.execute(
                "UPDATE items SET status = 'active', updated_at = now() "
                "WHERE id = %s AND status = ANY(%s) RETURNING id",
                (copy.item_id, list(RETIRED)),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE review_queue SET detail = COALESCE(detail, '{}'::jsonb) || %s "
                    "WHERE item_id = %s AND resolved AND reason = 'unverified_extraction'",
                    (stamp, copy.item_id),
                )
                reopen_unmooted_in(conn, [copy.item_id])
        done.append(copy._replace(restored=row is not None))
    return done
