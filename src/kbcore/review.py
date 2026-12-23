"""kbcore.review — the review queue for unverified/automatic knowledge (§7.3/§7.4).

Automatic extractions land in ``review_queue`` so a human can promote or reject
them in batches (Verdict V4). All SQL lives here (Invariant 2).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from kbcore import read_mask, retired, review_proposal, review_since, scope
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.models import REVIEW_REASONS, ReviewEntry

# auto_resolve_contradiction + its RECENCY GUARD (2026-10-24) live in
# kbcore.review_recency (this file sits at its ratchet); re-exported for callers.
from kbcore.review_recency import auto_resolve_contradiction, waits  # noqa: F401
from kbcore.supersede import supersede

logger = logging.getLogger("kbcore.review")


def queue_review_in(
    conn: psycopg.Connection,
    item_id: int | None,
    reason: str,
    detail: dict[str, Any] | None = None,
) -> int:
    """Enqueue a review-queue entry inside the caller's transaction.

    Composition point so an extraction can insert the item AND its review-queue
    row in one transaction — a crash between them must not leave an unverified
    item that is never surfaced for review (review finding).
    """
    if reason not in REVIEW_REASONS:
        raise InvalidOperation(
            f"unknown review reason {reason!r}; one of {', '.join(REVIEW_REASONS)}"
        )
    row = conn.execute(
        """
        INSERT INTO review_queue (item_id, reason, detail)
        VALUES (%s, %s, %s)
        RETURNING id
        """,
        (item_id, reason, Jsonb(detail or {})),
    ).fetchone()
    return int(row[0])


def queue_review(
    item_id: int | None,
    reason: str,
    detail: dict[str, Any] | None = None,
) -> int:
    """Enqueue a review-queue entry in its own transaction. Returns the row id."""
    with transaction() as conn:
        return queue_review_in(conn, item_id, reason, detail)


def open_review_by_reason(reason: str) -> tuple[int, dict[str, Any]] | None:
    """The oldest open review row ``(id, detail)`` for a reason, or None.

    Dedup + self-heal helper for the search-quality sentinel: it enqueues at most
    one open ``search_regression`` row and auto-resolves it once quality recovers.
    """
    with connect() as conn:
        row = conn.execute(
            "SELECT id, detail FROM review_queue "
            "WHERE resolved = false AND reason = %s ORDER BY id LIMIT 1",
            (reason,),
        ).fetchone()
    if row is None:
        return None
    return int(row[0]), (row[1] if isinstance(row[1], dict) else {})


def resolve_review(queue_id: int, note: str | None = None) -> None:
    """Mark a review row resolved (status flip, Invariant 5 — no item mutation).

    A generic close for item-less rows (the search-quality sentinel's regression
    flag) that promote/reject/supersede — all of which require an item — cannot.
    ``note`` merges ``{resolution, resolved_at}`` into the detail in the SAME UPDATE.
    """
    stamp = {"resolution": note, "resolved_at": datetime.now(UTC).isoformat()} if note else None
    with transaction() as conn:  # no note: NULL merge -> COALESCE keeps the detail byte-identical
        conn.execute(
            "UPDATE review_queue SET resolved = true, "
            "detail = COALESCE(detail || %s::jsonb, detail) WHERE id = %s",
            (Jsonb(stamp) if stamp else None, queue_id),
        )


def _visibility_gate() -> tuple[str, list]:
    """SQL fragment (+params) restricting review rows to items the request may read,
    or ('', []) (full access).

    Never list rows for items in projects the request cannot read (they leak
    withheld ids/titles/quotes). A NULL-item row → predicate not TRUE → dropped,
    matching stats.review_open. The row-level gate is NOT sufficient on its own:
    ``detail`` JSONB can carry cross-project titles/ids PAST it (a contradiction
    row whose item is granted may still reference the conflicting item in a
    withheld NDA project) — :func:`_scrub_detail` closes that for non-owners.
    """
    frag, params = scope.project_predicate("i.project")
    return (f"AND {frag}" if frag else "", params)


# review_queue.detail JSONB keys that reference an ITEM id (must pass readability
# for a non-owner, else the key/entry is dropped — no cross-project id oracle).
_DETAIL_ID_KEYS = frozenset(
    {"a_id", "b_id", "keep", "retire", "dup_of", "proposed_supersede", "item_id"}
)


# review_queue.detail keys a NON-OWNER reviewer may see (A11-3 deliverable 4 / FIX 4
# — an ALLOWLIST projection, replacing the former blocklist): only these known-safe
# keys survive, so free-text (triage 'rationale', evidence text) and any unknown or
# future key are DROPPED by default rather than riding a blocklist gap. Owner detail
# is returned verbatim by the caller (today's behavior, unchanged), so MCP
# kb_review_list inherits the identical wall for grantee reviewers.
_ALLOWED_TOP_KEYS = frozenset({"rejected_count", "reason"})
_ALLOWED_TRIAGE_KEYS = frozenset({"action", "dup_of"})  # dup_of is id-gated
_ALLOWED_SUGGESTION_KEYS = frozenset({"keep", "retire"})  # both id-gated
# search_regression sentinel metrics: pure numeric, carry no id / free-text.
_SENTINEL_METRIC_PREFIXES = ("baseline_", "observed_", "floor_")


def _detail_ids(node: Any, out: set[int]) -> None:
    """Collect every item-id reference anywhere in a detail tree (for one batched
    readability check)."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in _DETAIL_ID_KEYS and isinstance(v, int) and not isinstance(v, bool):
                out.add(v)
            else:
                _detail_ids(v, out)
    elif isinstance(node, list):
        for v in node:
            _detail_ids(v, out)


def _allow_subobject(node: Any, allowed: frozenset[str], readable: set[int]) -> dict[str, Any]:
    """Project a KNOWN detail sub-object (triage / suggested_resolution) to its
    allowlisted keys, id-gating any id-reference against ``readable`` — a withheld
    id ref is dropped so no cross-project id oracle survives (A11-3 FIX 4)."""
    out: dict[str, Any] = {}
    if not isinstance(node, dict):
        return out
    for k, v in node.items():
        if k not in allowed:
            continue
        if k in _DETAIL_ID_KEYS and isinstance(v, int) and not isinstance(v, bool):
            if v in readable:
                out[k] = v
            continue  # withheld id: drop the key
        out[k] = v
    return out


def _scrub_node(detail: dict[str, Any], readable: set[int]) -> dict[str, Any]:
    """Project the TOP-LEVEL detail dict to the NON-OWNER allowlist (A11-3 FIX 4).

    ALLOWLIST-by-construction (deliverable 4): only the known-safe top-level keys
    (``rejected_count`` / ``reason``), the search_regression sentinel metric keys, and
    the projected ``triage`` / ``suggested_resolution`` sub-objects survive. Every
    other key — cross-project ``a_id`` / ``b_id``, the free-text ``evidence`` array,
    triage ``rationale``, and any unknown/future key — is DROPPED, so a blocklist gap
    can never leak a withheld title/id to a grantee reviewer. Every id-reference that
    does survive must pass ``scope.readable_item_ids`` (batched by the caller).
    """
    out: dict[str, Any] = {}
    for k, v in detail.items():
        if k in _ALLOWED_TOP_KEYS or k == "epsilon" or k.startswith(_SENTINEL_METRIC_PREFIXES):
            out[k] = v
        elif k == "triage":
            proj = _allow_subobject(v, _ALLOWED_TRIAGE_KEYS, readable)
            if proj:
                out[k] = proj
        elif k == "suggested_resolution":
            proj = _allow_subobject(v, _ALLOWED_SUGGESTION_KEYS, readable)
            if proj:
                out[k] = proj
        # else: DROP — allowlist default-deny (unknown / free-text / withheld-id keys)
    return out


def _scrub_detail(conn: psycopg.Connection, detail: dict[str, Any]) -> dict[str, Any]:
    """The detail a NON-OWNER reviewer may see: an ALLOWLIST projection (A11-3 FIX 4).

    Owner callers skip this (verbatim detail). For a grantee, resolve every
    id-reference against ``scope.readable_item_ids`` in ONE batched SELECT, then
    project the tree to the known-safe keys — reused by the web /review cockpit AND
    MCP kb_review_list, so a future/unknown key never rides a blocklist gap.
    """
    ids: set[int] = set()
    _detail_ids(detail, ids)
    readable = scope.readable_item_ids(conn, list(ids)) if ids else set()
    return _scrub_node(detail, readable)


@read_mask.masked
def list_open_review(limit: int | None = None) -> list[ReviewEntry]:
    """Unresolved review-queue rows joined to their item (kb review list, §7.4).

    ``limit`` caps the number of rows returned (oldest-first by queue id) so a
    connector result never blows the context budget after a big nightly extraction;
    None returns all. Pair with :func:`count_open_review` to report truncation.
    """
    gate, gate_params = _visibility_gate()
    lim = "LIMIT %s" if limit is not None else ""
    params: list = [*gate_params, *([int(limit)] if limit is not None else [])]
    is_owner = scope.current().is_owner
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT rq.id, rq.reason, rq.item_id, i.title, i.status, s.trust, rq.detail
            FROM review_queue rq
            LEFT JOIN items i ON i.id = rq.item_id
            LEFT JOIN sources s ON s.id = i.source_id
            WHERE rq.resolved = false {gate}
            ORDER BY rq.id
            {lim}
            """,  # noqa: S608 — gate/lim are constant fragments; values are parameterized
            params,
        ).fetchall()
        entries = []
        for r in rows:
            raw = r[6] if isinstance(r[6], dict) else {}
            # A11-3 deliverable 4: a NON-OWNER reviewer gets a scrubbed detail so a
            # withheld project's title/id can never ride the JSONB past the row gate;
            # the owner keeps today's verbatim detail. Scrub inside this connection so
            # the batched readability check reuses the same scope predicate.
            detail = raw if is_owner else _scrub_detail(conn, raw)
            entries.append(
                ReviewEntry(
                    queue_id=r[0],
                    reason=r[1],
                    item_id=r[2],
                    title=r[3],
                    status=r[4],
                    trust=r[5],
                    detail=detail,
                    waits=waits(detail),
                )
            )
    return entries


def count_open_review() -> int:
    """Total open review rows visible to this instance (cheap COUNT for truncation).

    Uses the same public gate as :func:`list_open_review`; needs the items LEFT JOIN
    so the gate's ``i.project`` predicate resolves (NULL-item rows drop under it).
    """
    gate, gate_params = _visibility_gate()
    with connect() as conn:
        row = conn.execute(
            f"""
            SELECT count(*) FROM review_queue rq
            LEFT JOIN items i ON i.id = rq.item_id
            WHERE rq.resolved = false {gate}
            """,  # noqa: S608 — gate is a constant fragment; values ride params
            gate_params,
        ).fetchone()
    return int(row[0])


def _queued_item_id(conn: psycopg.Connection, queue_id: int) -> int:
    """Resolve a review-queue row to its item id, gating READABILITY first.

    Readability BEFORE writability (supersede's ordering): ``assert_writable``'s
    rejection embeds the PROJECT NAME, so probing queue ids would let a
    non-owner resolver enumerate withheld (NDA) project names. A row whose item
    the request cannot read must be byte-identical to a missing row — the SAME
    "does not exist" NotFound, never a project-naming error (no-oracle
    guarantee, PLAN.md §10).

    LOCKED + RE-CHECKED (review #8 H13a): the row is read ``FOR UPDATE OF rq`` and
    its ``resolved`` flag checked AFTER the walls, exactly as :func:`dismiss` does.
    A promote racing an auto-apply/bulk reject (or the reverse) therefore waits for
    the other resolver's commit and then refuses the already-resolved row instead
    of minting an archived-but-verified item. The readability wall still runs
    BEFORE the resolved check, so a withheld row is indistinguishable open or
    resolved (the same byte-identical NotFound either way).
    """
    row = conn.execute(
        """
        SELECT rq.item_id, i.project, rq.resolved
        FROM review_queue rq LEFT JOIN items i ON i.id = rq.item_id
        WHERE rq.id = %s FOR UPDATE OF rq
        """,
        (queue_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"review queue row {queue_id} does not exist")
    if row[0] is None:
        # FIX 1 (A11-3 reject-path item-less oracle): a NULL-item sentinel row must be
        # BYTE-IDENTICAL to a missing/withheld row for a NON-OWNER — otherwise a
        # non-owner reject (or any future non-owner promote) of an item-less
        # search_regression sentinel qid raises InvalidOperation (→ web 403) while
        # missing/withheld rows raise NotFound (→ 404), an existence oracle for those
        # sentinel rows. The OWNER keeps today's behavior (can still see/act on
        # sentinel rows), so reject AND promote now inherit the byte-identical 404
        # that dismiss already has.
        if not scope.current().is_owner:
            raise NotFound(f"review queue row {queue_id} does not exist")
        raise InvalidOperation(f"review queue row {queue_id} has no associated item")
    scope.assert_readable(row[1], f"review queue row {queue_id} does not exist")
    # Readable now, so a write-rejection may safely name the project
    # (public-only instance: cannot resolve a review for a non-public item).
    scope.assert_writable(row[1])
    if row[2]:
        raise InvalidOperation(f"review queue row {queue_id} is already resolved")
    return row[0]


def _lock_current(conn: psycopg.Connection, item_id: int) -> None:
    """Lock the item a row decides about, and refuse one that is no longer current.

    A replaced or folded item left search for good: promoting it would change nothing that
    anybody sees, and rejecting it would overwrite the state ``kb review restore`` needs.
    """
    row = conn.execute("SELECT status FROM items WHERE id = %s FOR UPDATE", (item_id,)).fetchone()
    if row[0] not in ("active", "pending"):
        raise InvalidOperation(retired.describe(conn, item_id, row[0]) + ". Nothing was changed")


def promote(queue_id: int, *, replaces: int | None = None) -> int:
    """Promote the queued item to trust='verified' (on its source) + resolve the row.

    OWNER-ONLY (FIX 3a, A11-3 findings 1/2/9/12/15): the unverified->verified trust
    escalation is the highest-privilege review action, so it is gated at the kbcore
    CHOKEPOINT (Invariant 2) — ``require_owner`` runs BEFORE row resolution and is
    per-principal-constant (target-independent), so it leaks no existence oracle.
    CLI/worker run as implicit OWNER and MCP already require_owner; this makes a
    trust escalation from a non-owner impossible on EVERY surface, present or future.

    QUARANTINE LIFECYCLE (A11-3 finding 6): a status='pending' item (a non-owner WEB
    save held out of retrieval) also flips to 'active' in the SAME transaction, so
    pending+unverified becomes active+verified (visible) atomically.

    PROPOSED SUPERSESSION (kbcore.web_write.supersede_for_review): a web supersede
    parks the REPLACEMENT as pending+queued and leaves the OLD item ACTIVE (so a
    contributor can never hide verified knowledge behind an invisible pending item).
    The actual supersession is deferred to owner promotion: when the row's ``detail``
    carries ``proposed_supersede``, the old item is retired in this same transaction. If
    something else replaced it meanwhile, all of it is refused and the row stays open; the
    owner may then name another item to replace (``replaces``, :mod:`kbcore.review_proposal`).

    RACE-SAFE (review #8 H13a): ``_queued_item_id`` locks the row (``FOR UPDATE OF
    rq``) and refuses one already resolved, so a bulk/auto reject that commits first
    makes this raise ``InvalidOperation`` rather than verify an archived item;
    :func:`_lock_current` refuses an item that was retired some other way.
    """
    scope.require_owner("promote")
    with transaction() as conn:
        item_id = _queued_item_id(conn, queue_id)
        _lock_current(conn, item_id)
        drow = conn.execute("SELECT detail FROM review_queue WHERE id = %s", (queue_id,)).fetchone()
        detail = drow[0] if drow and isinstance(drow[0], dict) else {}
        became = conn.execute(
            "UPDATE sources SET trust = 'verified' WHERE trust <> 'verified' "
            "AND id = (SELECT source_id FROM items WHERE id = %s) RETURNING id",
            (item_id,),
        ).fetchone()
        # Un-quarantine: pending web save -> active. Guarded so a non-pending row
        # (already-active extraction) is left exactly as it was (Invariant 5 flip).
        conn.execute(
            "UPDATE items SET status = 'active', updated_at = now() "
            "WHERE id = %s AND status = 'pending'",
            (item_id,),
        )
        stamp = review_since.stamp() if became else {}  # when, and by which sign-in
        conn.execute(
            "UPDATE review_queue SET resolved = true, "
            "detail = COALESCE(detail, '{}'::jsonb) || %s WHERE id = %s",
            (Jsonb(stamp), queue_id),
        )
        review_proposal.carry_out(conn, queue_id, item_id, detail, replaces)
    logger.info("promoted item %s (queue %s), sign-in: %s", item_id, queue_id, scope.sign_in())
    return item_id


def reject(queue_id: int) -> int:
    """Archive the queued item (Invariant 5: status flip, never delete) + resolve the row.

    AUTHORIZATION (FIX 3b/3d, A11-3 findings 1/2/12/15) enforced at the kbcore
    CHOKEPOINT (Invariant 2): requires ``CAP_REVIEW_RESOLVE`` (per-principal-constant
    -> oracle-safe, precedes row resolution) AND — for a non-owner — the readable-
    then-writable project walls via ``_queued_item_id``. CONFINED TO UNVERIFIED: a
    non-owner may reject only an item whose source ``trust='unverified'``; archiving
    verified knowledge is a retrieval-suppression primitive that stays owner-only
    (a NULL/absent source trust counts as verified/protected). Owner short-circuits
    both the cap and the confinement. RACE-SAFE (review #8 H13a): the row is locked
    and re-checked in ``_queued_item_id`` — a promote that committed first makes this
    raise ``InvalidOperation`` instead of archiving freshly verified knowledge.
    """
    scope.require_cap(scope.CAP_REVIEW_RESOLVE, "reject")
    with transaction() as conn:
        item_id = _queued_item_id(conn, queue_id)
        _lock_current(conn, item_id)
        if not scope.current().is_owner:
            row = conn.execute(
                "SELECT s.trust FROM sources s JOIN items i ON i.source_id = s.id WHERE i.id = %s",
                (item_id,),
            ).fetchone()
            if row is None or row[0] != "unverified":
                raise InvalidOperation(
                    f"review queue row {queue_id} targets protected knowledge; "
                    "archiving it is available to the KB owner only"
                )
        conn.execute(
            "UPDATE items SET status = 'archived', updated_at = now() WHERE id = %s",
            (item_id,),
        )
        conn.execute("UPDATE review_queue SET resolved = true WHERE id = %s", (queue_id,))
    return item_id


def dismiss(queue_id: int) -> None:
    """Close ANY open row, item untouched (owner decision 2026-07-18, Invariant 5).

    The generic per-row drain promote/reject cannot be: it needs no item, so it
    also closes item-less rows (the search_regression sentinel row previously
    had no dismissing tool — known gap). Only ``resolved`` flips and ``detail``
    gains an ``auto_resolution`` stamp; item status and source trust are never
    touched.

    AUTHORIZATION (FIX 3b/3c, A11-3 findings 1/2/14) enforced at the kbcore
    CHOKEPOINT (Invariant 2): requires ``CAP_REVIEW_RESOLVE`` (per-principal-
    constant -> oracle-safe, precedes row resolution) AND — for a non-owner — the
    SAME readable-then-writable resolution promote/reject get. A missing row, an
    item-less sentinel row (for a non-owner), OR a not-readable project ALL raise
    the byte-identical ``NotFound("review queue row {id} does not exist")``, so a
    grantee cannot probe the existence/state of withheld-project or sentinel rows;
    the readability wall runs BEFORE the already-resolved check so a withheld row
    is indistinguishable whether open or resolved. Owner behavior is unchanged: it
    still drains item-less sentinel rows and sees today's messages.
    """
    scope.require_cap(scope.CAP_REVIEW_RESOLVE, "dismiss")
    is_owner = scope.current().is_owner
    with transaction() as conn:
        row = conn.execute(
            "SELECT rq.item_id, rq.resolved, i.project "
            "FROM review_queue rq LEFT JOIN items i ON i.id = rq.item_id "
            "WHERE rq.id = %s FOR UPDATE OF rq",
            (queue_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"review queue row {queue_id} does not exist")
        item_id, resolved, project = row
        if not is_owner:
            # An item-less sentinel row or a withheld project must be byte-identical
            # to a missing row (no existence/state oracle); only after readability
            # passes may assert_writable name the project.
            if item_id is None:
                raise NotFound(f"review queue row {queue_id} does not exist")
            scope.assert_readable(project, f"review queue row {queue_id} does not exist")
            scope.assert_writable(project)
        if resolved:
            raise InvalidOperation(f"review queue row {queue_id} is already resolved")
        stamp = {"auto_resolution": {"kind": "dismissed", "at": datetime.now(UTC).isoformat()}}
        conn.execute(
            "UPDATE review_queue SET resolved = true, "
            "detail = COALESCE(detail, '{}'::jsonb) || %s WHERE id = %s",
            (Jsonb(stamp), queue_id),
        )


def resolve_via_supersede(queue_id: int, new_item_id: int) -> int:
    """Supersede the flagged item with an existing item, then resolve the row.

    For contradictions: the reviewer keeps ``new_item_id`` and retires the older,
    conflicting one via kbcore.supersede (immutable-safe). Returns the flagged id.
    """
    with connect() as conn:
        item_id = _queued_item_id(conn, queue_id)
    supersede(item_id, new_item_id=new_item_id, reason="review: superseded via contradiction")
    with transaction() as conn:
        conn.execute("UPDATE review_queue SET resolved = true WHERE id = %s", (queue_id,))
    return item_id


def close_contradiction_rows_for(a_id: int, b_id: int) -> int:
    """Close open contradiction rows for a pair that auto-resolution settled.

    Matches the {a_id, b_id} detail in either order. Closing (resolved=true) is
    a status flip, not a delete (Invariant 5); the underlying items already
    carry the supersession trail.
    """
    with transaction() as conn:
        rows = conn.execute(
            """
            UPDATE review_queue SET resolved = true
            WHERE resolved = false AND reason = 'contradiction'
              AND ((detail->>'a_id')::bigint, (detail->>'b_id')::bigint) IN ((%s, %s), (%s, %s))
            RETURNING id
            """,
            (a_id, b_id, b_id, a_id),
        ).fetchall()
    return len(rows)


def apply_suggestion(queue_id: int) -> int:
    """Execute an open row's suggested resolution NOW (human-invoked early apply).

    Returns the retired item id. Raises when the row is missing, already
    resolved, or carries no suggestion.
    """
    with connect() as conn:
        row = conn.execute(
            "SELECT detail, resolved FROM review_queue WHERE id = %s", (queue_id,)
        ).fetchone()
    if row is None:
        raise NotFound(f"review row {queue_id} does not exist")
    detail, resolved = row
    if resolved:
        raise InvalidOperation(f"review row {queue_id} is already resolved")
    sugg = (detail or {}).get("suggested_resolution")
    if not sugg:
        raise InvalidOperation(f"review row {queue_id} has no suggested resolution")
    supersede(
        sugg["retire"], new_item_id=sugg["keep"], reason="review: applied evidence suggestion"
    )
    with transaction() as conn:
        conn.execute("UPDATE review_queue SET resolved = true WHERE id = %s", (queue_id,))
    return sugg["retire"]
