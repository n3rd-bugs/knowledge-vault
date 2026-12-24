"""kbcore.review_list — the open rows of the review queue, filtered and page by page (§7.4).

The queue holds tens of thousands of machine notes, which the nightly triage works through, and a
few rows that only the owner can settle. So every list (web page, command line, MCP tool, REST)
starts with those few, and never sends more than a page. Each row brings the text of the notes it
asks about, both sides of a contradiction above all, so that nobody has to look them up first.
"""

from __future__ import annotations

from typing import Any

import psycopg
from pydantic import BaseModel

from kbcore import read_mask, scope
from kbcore.db import connect
from kbcore.errors import InvalidOperation
from kbcore.models import REVIEW_REASONS, ReviewEntry, ReviewNote
from kbcore.review_recency import HOLD_KEY, waits
from kbcore.triage_sql import sql_worth_a_yes

WAITING, ALL = "waiting", "all"
CONFIRM = "confirm"
#: What a list can show: what only the owner can settle, one kind of row, the machine notes that
#: a strong model would confirm (kbcore.review_verdicts), or everything.
SHOWS = (WAITING, *REVIEW_REASONS, CONFIRM, ALL)
PAGE, MAX_PAGE = 50, 200
SAYS_CHARS = 400  # nearly every note is shorter

_FROM = """
    FROM review_queue rq
    LEFT JOIN items i ON i.id = rq.item_id
    LEFT JOIN sources s ON s.id = i.source_id
    WHERE rq.resolved = false
"""


class ReviewPage(BaseModel):
    entries: list[ReviewEntry]  # the newest first
    #: How many rows each value of SHOWS finds, on all pages. CONFIRM is there only if it finds one
    #: or was asked for.
    open: dict[str, int]
    before: int | None = None  # asks for the next page; None: this is the last one


@read_mask.masked
def page(
    show: str = WAITING,
    project: str | None = None,
    before: int | None = None,
    limit: int = PAGE,
) -> ReviewPage:
    """One page of open rows that the caller may read. ``before`` is the queue id that the page
    in front of it ended with."""
    if show not in SHOWS:
        raise InvalidOperation(f"show must be one of {', '.join(SHOWS)}")
    limit = max(1, min(limit, MAX_PAGE))
    with connect() as conn:
        where, params = _visibility_gate()
        if project:
            where, params = f"{where} AND i.project = %s", [*params, project]
        waiting = _waiting(conn)
        found = dict(
            conn.execute(
                f"SELECT rq.reason, count(*) {_FROM} {where} GROUP BY 1",  # noqa: S608
                params,
            ).fetchall()
        )
        found[ALL] = sum(found.values())
        found[WAITING], confirm = conn.execute(
            f"SELECT count(*) FILTER (WHERE rq.id = ANY(%s)), "  # noqa: S608
            f"count(*) FILTER (WHERE {sql_worth_a_yes()}) {_FROM} {where}",
            [waiting, *params],
        ).fetchone()
        if confirm or show == CONFIRM:  # some of the machine notes, already counted in ALL
            found[CONFIRM] = confirm
        if show == WAITING:
            where, params = f"{where} AND rq.id = ANY(%s)", [*params, waiting]
        elif show == CONFIRM:
            where = f"{where} AND {sql_worth_a_yes()}"
        elif show != ALL:
            where, params = f"{where} AND rq.reason = %s", [*params, show]
        if before is not None:
            where, params = f"{where} AND rq.id < %s", [*params, before]
        entries = _entries(conn, f"{where} ORDER BY rq.id DESC LIMIT %s", [*params, limit + 1])
        more, entries = len(entries) > limit, entries[:limit]
        _add_notes(conn, entries)
    return ReviewPage(
        entries=entries,
        open={name: found.get(name, 0) for name in SHOWS if name != CONFIRM or name in found},
        before=entries[-1].queue_id if more else None,
    )


@read_mask.masked
def list_open_review(limit: int | None = None, reason: str | None = None) -> list[ReviewEntry]:
    """Every open row, or every one of a kind, the oldest first and without the notes' texts:
    for a command that works through all of them. A list that somebody reads is a :func:`page`."""
    where, params = _visibility_gate()
    if reason:
        where, params = f"{where} AND rq.reason = %s", [*params, reason]
    with connect() as conn:
        return _entries(conn, f"{where} ORDER BY rq.id LIMIT %s", [*params, limit])


def _waiting(conn: psycopg.Connection) -> list[int]:
    """What only the owner can settle: everything but the machine notes, which triage and expiry
    work through, and the contradictions that no guard holds (kbcore.review_recency)."""
    rows = conn.execute(
        "SELECT id, reason, detail FROM review_queue "
        "WHERE resolved = false AND reason <> 'unverified_extraction' "
        "AND (reason <> 'contradiction' OR detail ? %s)",
        (HOLD_KEY,),
    ).fetchall()
    return [row_id for row_id, reason, detail in rows if reason != "contradiction" or waits(detail)]


def _entries(conn: psycopg.Connection, where: str, params: list) -> list[ReviewEntry]:
    rows = conn.execute(
        f"SELECT rq.id, rq.reason, rq.item_id, i.title, i.status, s.trust, rq.detail "  # noqa: S608
        f"{_FROM} {where}",  # constant fragments; every value is a parameter
        params,
    ).fetchall()
    is_owner = scope.current().is_owner
    entries = []
    for queue_id, reason, item_id, title, status, trust, raw in rows:
        # A11-3 deliverable 4: a NON-OWNER reviewer gets a scrubbed detail so a withheld
        # project's title/id can never ride the JSONB past the row gate; the owner keeps the
        # verbatim detail. Scrubbed on this connection, so the batched readability check
        # reuses the same scope predicate.
        detail = raw if isinstance(raw, dict) else {}
        if not is_owner:
            detail = _scrub_detail(conn, detail)
        entries.append(
            ReviewEntry(
                queue_id=queue_id,
                reason=reason,
                item_id=item_id,
                title=title,
                status=status,
                trust=trust,
                detail=detail,
                waits=waits(detail),
            )
        )
    return entries


def _asks_about(entry: ReviewEntry) -> list[tuple[str, int]]:
    """The notes to judge, as (role, item id). The ids come from the detail as the caller may see
    it, so a reviewer gets none from a project that they cannot read."""
    detail = entry.detail
    if entry.reason == "contradiction" and {"a_id", "b_id"} <= detail.keys():
        return [("A", detail["a_id"]), ("B", detail["b_id"])]
    notes = [("", entry.item_id)]
    notes.append(("would replace", detail.get("proposed_supersede")))  # kbcore.web_write
    notes.append(("duplicate of", (detail.get("triage") or {}).get("dup_of")))
    return [(role, item_id) for role, item_id in notes if item_id]


def _add_notes(conn: psycopg.Connection, entries: list[ReviewEntry]) -> None:
    asked = {e.queue_id: _asks_about(e) for e in entries}
    rows = conn.execute(
        "SELECT i.id, i.title, i.project, COALESCE(s.trust, 'verified'), i.status, i.created_at, "
        "left(i.body, %s) FROM items i LEFT JOIN sources s ON s.id = i.source_id "
        "WHERE i.id = ANY(%s)",
        (SAYS_CHARS + read_mask.MARGIN, [i for notes in asked.values() for _, i in notes]),
    ).fetchall()
    found = {row[0]: row[1:] for row in rows}
    for entry in entries:
        for role, item_id in asked[entry.queue_id]:
            if item_id in found:
                title, project, trust, status, created_at, body = found[item_id]
                entry.notes.append(
                    ReviewNote(
                        role=role,
                        item_id=item_id,
                        title=title,
                        project=project,
                        trust=trust,
                        status=status,
                        created_at=created_at,
                        says=_start(body),
                    )
                )


def _start(body: str) -> str:
    """The first lines, cut at a word. A secret is hidden before the cut, which could leave half
    of it in no shape that a rule knows (kbcore.read_mask.excerpts)."""
    text = " ".join(read_mask.hidden(body).split())
    return text if len(text) <= SAYS_CHARS else f"{text[:SAYS_CHARS].rsplit(' ', 1)[0]} …"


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
