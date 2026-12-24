"""kbcore.evidence — corroboration counts for open contradictions (weightage).

When the nightly pass flags ``a -contradicts-> b``, arbitration is easier with
evidence: items semantically near the pair are judged by the local LLM as
supporting side A, side B, or neither, and the counts (raw + trust-weighted)
are stored on the OPEN review row's ``detail`` JSONB. Nightly repo seeds and
session flushes keep adding corroborating items, so the nightly step refreshes
these counts until the row is resolved. Updating ``detail`` on an open row is
additive enrichment (JSONB merge — existing keys preserved, nothing deleted).
All SQL lives here (Invariant 2); the GPU-bound judging is invoked only from
the nightly consolidation worker (Invariant 8).

UNJUDGED ENTRIES (KB 68380). A judge reply that names no side — 16% of the gemma4
calls on ~9.5k-token fitted prompts think until the context window cuts them — is
not a considered 'neither': it is kept in the list as ``no_verdict`` and its trust
weight is counted AGAINST a suggestion's margin (as if it had backed the losing
side), so a vote nobody cast can never tip a pair into an auto-resolution. Seeds
are fixed, so the same cut recurs on every refresh: without this, a cut on the
losing side's only supporter would have created a stable suggestion.

ONE SOURCE, ONE VOTE. A session that restates a claim in eight windows is one witness, not
eight, so its items count once per side, with the best trust among them. And the slots go
round: the two sides name candidates in turn, and each side names every source once before
it names one again. Many near-copies would otherwise take the slots of witnesses that have a
vote of their own, on the other side or on theirs.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from typing import Any

from psycopg.types.json import Jsonb

from kbcore import llm
from kbcore.consolidation import item_pair_texts
from kbcore.db import connect, transaction
from kbcore.graph import similar

logger = logging.getLogger("kbcore.evidence")
# Verified sources (curated docs, human-approved items) outweigh unverified
# session extractions when tallying which side the corpus supports.
TRUST_WEIGHTS = {"verified": 2, "unverified": 1}
MAX_CANDIDATES = 8  # LLM judge calls per pair per night (cost bound)
# Nearest-neighbour fan per side: as many as the vector index looks at for one question
# (pgvector's default hnsw.ef_search), because one session may fill many of the places.
SIMILAR_K = 40
# Suggestion / auto-resolve thresholds (owner V4 refinement, 2026-07): a side
# must have >=2 supporters, weighted score >=4, and >=3x the other side's
# weight to be SUGGESTED; the suggestion must then hold for 2 consecutive
# nightly refreshes before the worker auto-resolves (kb_auto_resolve_evidence).
SUGGEST_MIN_SUPPORTERS = 2
SUGGEST_MIN_WEIGHT = 4
SUGGEST_MARGIN = 3
AUTO_RESOLVE_STREAK = 2
# ...and each streak step needs a new NIGHT (KB 61594): the pass taking it must START at least
# STREAK_MIN_GAP after the pass that took the row's step before. Nightly passes start 24 h
# apart; a boot catch-up or an owner's run after the day's nightly starts sooner than that, so
# it refreshes a row the nightly stepped without advancing it. (2026-11-07: two reboots'
# catch-up passes resolved rows 10 h after their first refresh.)
STREAK_MIN_GAP = timedelta(hours=23)
STREAK_STAMP = "streak_pass_at"  # detail key: START (UTC ISO) of the pass that took the step
#: Since the last :func:`take_counts` (the run report's ``evidence_no_verdict`` meta): judge
#: replies that named no side, the pairs they hit, and suggestions they held back.
NO_VERDICT: dict[str, int] = {"entries": 0, "pairs": 0, "suggestions_held": 0}


def open_contradiction_rows() -> list[tuple[int, int, int, dict[str, Any]]]:
    """Open contradiction rows whose BOTH items are still active.

    Returns ``(queue_id, a_id, b_id, prior_detail)`` ordered so never-enriched
    rows come first — new contradictions get evidence before refreshes consume
    the nightly cap. The prior detail carries last night's suggestion (for the
    stability streak). Rows whose items were resolved away (superseded /
    archived) are skipped: the conflict is moot, judging it would waste GPU.
    """
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT rq.id,
                   (rq.detail->>'a_id')::bigint,
                   (rq.detail->>'b_id')::bigint,
                   rq.detail
            FROM review_queue rq
            JOIN items ia ON ia.id = (rq.detail->>'a_id')::bigint AND ia.status = 'active'
            JOIN items ib ON ib.id = (rq.detail->>'b_id')::bigint AND ib.status = 'active'
            WHERE rq.resolved = false AND rq.reason = 'contradiction'
            ORDER BY (rq.detail->>'evidence_updated') NULLS FIRST, rq.id
            """
        ).fetchall()
    return [(r[0], r[1], r[2], r[3] or {}) for r in rows]


def suggestion_for(
    a_id: int, b_id: int, in_favor: dict[str, int], weighted: dict[str, int], unjudged: int = 0
) -> dict[str, Any] | None:
    """The suggested resolution when one side's evidence is decisively lopsided — and stays
    so even if every ``unjudged`` vote (trust weight of no-verdict entries) had gone to the
    other side: an unknown is never read as support (KB 68380)."""
    for winner, loser in (("a", "b"), ("b", "a")):
        if (
            in_favor[winner] >= SUGGEST_MIN_SUPPORTERS
            and weighted[winner] >= SUGGEST_MIN_WEIGHT
            and weighted[winner] >= SUGGEST_MARGIN * (weighted[loser] + unjudged)
        ):
            keep = a_id if winner == "a" else b_id
            retire = b_id if winner == "a" else a_id
            return {
                "action": "supersede",
                "keep": keep,
                "retire": retire,
                "rule": (
                    f"evidence: {in_favor[winner]} supporters, "
                    f"w{weighted[winner]} vs w{weighted[loser]}"
                    + (f" (+w{unjudged} unjudged)" if unjudged else "")
                ),
            }
    return None


def next_streak(
    prior: Mapping[str, Any], sugg: Mapping[str, Any] | None, pass_at: datetime
) -> tuple[int, str | None]:
    """``(suggestion_streak, STREAK_STAMP)`` after a refresh in the pass started ``pass_at``.

    No suggestion: 0. A new or changed one: 1, stamped with this pass. The same one again: one
    more and a new stamp only when this pass started :data:`STREAK_MIN_GAP` after the stamped
    one; sooner, the streak and its stamp stand. A row streaked before the stamp existed is
    judged by its last refresh (``evidence_updated``), which set its streak; one with neither
    time advances, as every row did before.
    """
    if not sugg:
        return 0, None
    prev = prior.get("suggested_resolution") or {}
    streak = int(prior.get("suggestion_streak") or 0)
    if streak < 1 or (prev.get("keep"), prev.get("retire")) != (sugg["keep"], sugg.get("retire")):
        return 1, pass_at.isoformat()
    stamp = prior.get(STREAK_STAMP) or prior.get("evidence_updated")
    last = utc_instant(stamp)
    if last is None or pass_at - last >= STREAK_MIN_GAP:
        return streak + 1, pass_at.isoformat()
    return streak, str(stamp)


def utc_instant(value: Any) -> datetime | None:
    """An ISO-8601 instant as an aware datetime (naive = UTC, Invariant 7); None if unreadable."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


#: The local flush (kbworker.sessions) names one PIECE of a transcript: ``<path>:<start>-<end>``,
#: and ``#p<n>`` per queue row. Any other address is its sender's own word for a whole session,
#: whatever it ends in (``session:20261223-1015``).
_PIECE = re.compile(r"^(/.*?)(:\d+-\d+)?(#p\d+)?$")


def candidate_texts(item_ids: Sequence[int]) -> dict[int, tuple[str, str, str, str]]:
    """``id -> (title, body, trust, source)`` for the judge, in one query. ``source`` is the
    same for all items of one session and differs for everything else. The note of an answer in
    a dialog (:mod:`kbcore.answers`) has an address of its own, so its queue row names the session.
    """
    ids = sorted({int(i) for i in item_ids})
    if not ids:
        return {}
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT i.id, i.title, i.body, COALESCE(s.trust, 'verified'),
                   CASE WHEN s.kind = 'session'
                        THEN coalesce(btrim(q.meta->>'source_uri'), s.uri) END
            FROM items i LEFT JOIN sources s ON s.id = i.source_id
            LEFT JOIN ingest_queue q ON q.id = (i.meta->'dialog'->>'queue_id')::bigint
            WHERE i.id = ANY(%s)
            """,
            (ids,),
        ).fetchall()
    return {r[0]: (r[1], r[2], r[3], _PIECE.sub(r"\1", r[4] or "") or f"item {r[0]}") for r in rows}


def _each_source_first(
    fan: Sequence[int], texts: Mapping[int, tuple[str, str, str, str]]
) -> list[int]:
    """One side's neighbours, nearest first: every source once, then the repeats, which have
    no vote of their own and only fill the slots that are left."""
    nearest: dict[str, int] = {}
    for cid in fan:
        nearest.setdefault(texts[cid][3], cid)
    return list(dict.fromkeys([*nearest.values(), *fan]))


def gather_evidence(a_id: int, b_id: int) -> dict[str, Any]:
    """Judge the items nearest to a contradiction pair; return the detail payload.

    Pure gather — no writes. Candidates are the ``similar()`` fans of both sides
    (minus the pair itself, minus summary/report items — a summary derived from one
    side would trivially echo it), taken in turn, each source before its repeats, and
    capped at :data:`MAX_CANDIDATES`. 'neither' judgements are kept in the evidence
    list for audit but excluded from the counts; a reply that named no side is kept as
    ``no_verdict`` and weighs against the margin. One source has one vote per side
    (module docstring).
    """
    fans = [
        [
            h.item_id
            for h in similar(anchor, k=SIMILAR_K)
            if h.item_id not in (a_id, b_id) and h.type not in ("summary", "report")
        ]
        for anchor in (a_id, b_id)
    ]
    texts = candidate_texts([cid for fan in fans for cid in fan])
    turns = zip_longest(*(_each_source_first(fan, texts) for fan in fans))
    ranked = list(dict.fromkeys(cid for turn in turns for cid in turn if cid is not None))

    (a_title, a_body), (b_title, b_body) = item_pair_texts(a_id, b_id)
    votes: dict[str, dict[str, int]] = {"a": {}, "b": {}, "unjudged": {}}  # source -> weight
    no_verdict = 0
    evidence: list[dict[str, Any]] = []
    for cid in ranked[:MAX_CANDIDATES]:
        c_title, c_body, trust, source = texts[cid]
        side = llm.evidence_side(a_title, a_body, b_title, b_body, c_title, c_body)
        entry = {"item_id": cid, "side": side or "neither", "trust": trust, "title": c_title}
        if side is None:  # the reply named no side: unknown, not 'neither' (KB 68380)
            entry["no_verdict"] = True
            no_verdict += 1
            logger.warning("evidence for pair %s/%s: item %s gave no verdict", a_id, b_id, cid)
        evidence.append(entry)
        cast = votes.get("unjudged" if side is None else side)
        if cast is not None:  # not 'neither'
            cast[source] = max(cast.get(source, 0), TRUST_WEIGHTS.get(trust, 1))
    in_favor = {side: len(votes[side]) for side in ("a", "b")}
    weighted = {side: sum(votes[side].values()) for side in ("a", "b")}
    unjudged = sum(votes["unjudged"].values())
    sugg = suggestion_for(a_id, b_id, in_favor, weighted, unjudged)
    if no_verdict:
        NO_VERDICT["entries"] += no_verdict
        NO_VERDICT["pairs"] += 1
        NO_VERDICT["suggestions_held"] += sugg is None and bool(
            suggestion_for(a_id, b_id, in_favor, weighted)
        )
    return {
        "a_id": a_id,
        "b_id": b_id,
        "in_favor_a": in_favor["a"],
        "in_favor_b": in_favor["b"],
        "weighted_a": weighted["a"],
        "weighted_b": weighted["b"],
        "evidence": evidence,
        "no_verdict": no_verdict,  # always written: the merge must overwrite a stale count
        "evidence_updated": datetime.now(UTC).isoformat(),
        # None (not absent) when no side dominates: the JSONB merge must
        # OVERWRITE a stale suggestion from a previous night, or a later flip
        # back could wrongly extend its streak.
        "suggested_resolution": sugg,
    }


def update_review_detail(queue_id: int, detail: dict[str, Any]) -> bool:
    """Merge ``detail`` into an OPEN review row's JSONB (additive enrichment).

    ``detail || %s`` preserves existing keys (``a_id``/``b_id`` and anything a
    future writer adds); resolved rows are never touched. Returns True iff a
    row was updated.
    """
    with transaction() as conn:
        row = conn.execute(
            "UPDATE review_queue SET detail = detail || %s "
            "WHERE id = %s AND resolved = false RETURNING id",
            (Jsonb(detail), queue_id),
        ).fetchone()
    return row is not None


def take_counts() -> dict[str, int]:
    """The no-verdict counts since the last call (non-zero only), then reset them."""
    out = {k: v for k, v in NO_VERDICT.items() if v}
    NO_VERDICT.update(dict.fromkeys(NO_VERDICT, 0))
    return out
