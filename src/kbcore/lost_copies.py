"""kbcore.lost_copies — facts of which every copy left search, and the way back.

Two notes can name each other as duplicate. The bulk path archived such rows one by one until
2026-12-23, so both copies were gone: on 2026-08-22 that hit about a hundred facts, two thirds
of which sessions had read. Nothing was deleted, so one copy can come back
(:mod:`kbcore.review_bulk_rejects` is why it cannot happen again).

A GROUP is every item tied together by "is a duplicate of": the stored triage verdicts, those
that were sent back for a new one because their target had died, and the ``derived_from`` edge
that a duplicate mark writes. It counts as lost in a project if a person archived one of the
project's items as a duplicate and no item of the group is active there.

A person can link two notes the same way (:func:`kbcore.graph.link`), and the two edges look
alike. The newest edge of a note that is a duplicate now is taken for its mark. Any other one may
be such a link: it counts as well, but a fact that would come back without it is listed with that
reason, for a person to look at, whatever the note at the other end is.

ONLY A DUPLICATE COMES BACK. An item that was archived for any other reason (noise, a note the
owner rejected although triage wanted to keep it, one they had confirmed before, ``kb
archive``, a repair) was retired on purpose, and what is said of one copy holds for the others.
Such a group is listed with the reason and stays as it is. The evidence is the verdicts and the
relations, not the item's status: rejecting an item sets "archived" over whatever was there.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import NamedTuple

from psycopg.types.json import Jsonb

from kbcore import cluster_util, consolidation, scope
from kbcore.db import connect, transaction
from kbcore.review_moot import reopen_unmooted_in
from kbcore.triage_sql import sql_closed_by_hand, sql_triage_field, sql_triage_prior_field

#: The states a lost copy can be in, and the only ones that :func:`restore` changes.
RETIRED = ("archived", "duplicate")
NEWER = "a newer version replaced it"
OTHER_REASON = "a copy was archived for another reason"
ELSEWHERE = "another project still has a copy"
LINKED = "a link says another copy exists"


class LostCopy(NamedTuple):
    item_id: int
    project: str
    type: str
    title: str
    copies: int  # items of the group in this project
    state: str  # how the chosen item left search
    left_on: date  # and when
    skip: str | None = None  # why it stays as it is; None = it can come back
    restored: bool = False
    members: tuple[int, ...] = ()  # the ids of those copies, the chosen one among them


class _Item(NamedTuple):
    status: str
    project: str
    type: str
    title: str
    marked: bool  # meta says who archived it and why: not the bulk path
    replaced: bool  # a newer version exists, whatever its own status says
    changed: datetime


def _graph(conn) -> tuple[list[set[int]], list[set[int]], set[int]]:
    """(groups that lost an item to a person's duplicate verdict, the same groups without the
    links that a person may have set, all such items)."""
    # The bulk path took unverified items only. One that a person had confirmed and that is
    # archived now went for another reason.
    verdicts = conn.execute(
        f"""
        SELECT rq.item_id, {sql_triage_field("dup_of")},
               rq.resolved AND i.status = 'archived' AND s.trust = 'unverified'
                 AND {sql_closed_by_hand()}
        FROM review_queue rq JOIN items i ON i.id = rq.item_id
        LEFT JOIN sources s ON s.id = i.source_id
        WHERE rq.reason = 'unverified_extraction'
          AND {sql_triage_field("action")} = 'reject_duplicate'
        UNION ALL
        SELECT rq.item_id, {sql_triage_prior_field("dup_of")}, false FROM review_queue rq
        WHERE rq.reason = 'unverified_extraction'
          AND {sql_triage_prior_field("action")} = 'reject_duplicate'
        """,  # noqa: S608 — constant triage-SQL fragments
    ).fetchall()
    # A summary is derived from its sources, a duplicate from its original: only the second
    # is meant, so the source end must be a retired note. The third column: it may be a person's
    # link (of a duplicate, the newest edge is the mark: kbcore.retired follows that one too).
    folded = conn.execute(
        """
        SELECT r.src_id, r.dst_id,
               i.status = 'archived' OR r.id < max(r.id) OVER (PARTITION BY r.src_id)
        FROM relations r JOIN items i ON i.id = r.src_id
        WHERE i.status IN ('duplicate', 'archived') AND i.type NOT IN ('summary', 'report')
          AND r.rel = 'derived_from' AND r.src_kind = 'item' AND r.dst_kind = 'item'
        """
    ).fetchall()
    said = [(i, int(d)) for i, d, _ in verdicts if d and d.isdigit()]
    folds = [(a, b) for a, b, unsure in folded if not unsure]
    links = [(a, b) for a, b, unsure in folded if unsure]
    by_hand = {i for i, _d, hand in verdicts if hand}

    def lost(edges: list[tuple[int, int]]) -> list[set[int]]:
        return [g for g in cluster_util.clusters(edges) if g & by_hand]

    return lost(said + folds + links), lost(said + folds), by_hand


def _items(conn, ids: list[int]) -> dict[int, _Item]:
    rows = conn.execute(
        """
        SELECT i.id, i.status, i.project, i.type, i.title,
               COALESCE(i.meta, '{}'::jsonb) ?| ARRAY['archived', 'repair'],
               i.superseded_by IS NOT NULL OR EXISTS (
                 SELECT 1 FROM relations r WHERE r.rel = 'supersedes'
                   AND r.dst_kind = 'item' AND r.dst_id = i.id),
               i.updated_at
        FROM items i WHERE i.id = ANY(%s)
        """,
        (ids,),
    ).fetchall()
    return {int(r[0]): _Item(*r[1:]) for r in rows}


def _choose(
    groups: list[set[int]], by_hand: set[int], info: dict[int, _Item], project: str | None
) -> list[LostCopy]:
    """For every lost group, the copy per project that should come back."""
    ranks = consolidation.item_ranks(list(info))
    out: list[LostCopy] = []
    for group in groups:
        members = [i for i in group if i in info]
        alive = {info[i].project for i in members if info[i].status == "active"}
        folded = {i for i in members if info[i].status == "duplicate"}
        folded |= {i for i in members if i in by_hand and not info[i].marked}
        if any(info[i].replaced for i in members):
            skip = NEWER
        elif any(info[i].status == "archived" and i not in folded for i in members):
            skip = OTHER_REASON
        else:
            skip = ELSEWHERE if alive else None
        homes = {info[i].project for i in folded & by_hand} - alive
        for home in sorted(homes if project is None else homes & {project}):
            copies = [i for i in folded if info[i].project == home]
            best = min(copies, key=lambda i: ranks[i])
            item = info[best]
            left = item.changed.date()
            out.append(
                LostCopy(
                    best,
                    home,
                    item.type,
                    item.title,
                    len(copies),
                    item.status,
                    left,
                    skip,
                    members=tuple(sorted(copies)),
                )
            )
    return out


def find(project: str | None = None) -> list[LostCopy]:
    """Read-only: for every lost group, the copy per project that should come back, chosen by
    the nightly dedupe's rule (oldest verified, else oldest). Groups that stay as they are
    carry the reason in ``skip``."""
    scope.require_owner("lost copies")
    with connect() as conn:
        groups, unlinked, by_hand = _graph(conn)
        info = _items(conn, sorted(set().union(*groups)))
    # The links decide what comes back, but every fact is listed with its own copies and reason.
    own = {c.item_id: c for c in _choose(unlinked, by_hand, info, project)}
    out: list[LostCopy] = []
    for c in _choose(groups, by_hand, info, project):
        fact = own.pop(c.item_id, c)
        out.append(fact._replace(skip=LINKED) if c.skip and not fact.skip else fact)
    out += [fact._replace(skip=fact.skip or LINKED) for fact in own.values()]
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
