"""kbcore.rerank — optional cross-encoder rerank leg over the fused candidates.

A llama-server sidecar (Qwen3-Reranker-0.6B GGUF, ``--reranking --pooling
rank``) scores the top fused candidates against the query and reorders them.
Measured 2026-07-18: ~425 ms warm for 20 x ~500-token docs on the 4080S GPU
(inside the 2 s interactive budget); golden-pair sanity 0.99994 vs 3e-05 —
the broken-GGUF failure mode (uniform ~e-23 scores) is guarded by tests and
the deploy AC.

Fail-open by design: ANY sidecar failure (down, timeout, malformed reply)
returns the fused order unchanged — the reranker may only ever REORDER, never
drop, add, or fail a search. Inert unless ``kb_rerank_url`` is set.

Score handling: ``_to_hits`` re-sorts by score (verified-first tie-break), so
reordering the list alone would be undone. Instead the window's own fused
scores are reassigned to the new order (best rerank gets the highest, and so
on; a tie drops by an ulp) — order survives the re-sort within the window and
the score SCALE stays as fused. Within the window that
reassignment CAN reorder an expansion neighbor above its seed (review #5
val-2): deliberate — the cross-encoder read both documents against the query,
which outranks the query-blind seed clamp. The tail beyond the window is
never touched.
"""

from __future__ import annotations

import logging
import math
import threading
import time

import httpx

from kbcore import rerank_prior
from kbcore.config import settings

logger = logging.getLogger("kbcore.rerank")

_DOC_BODY_CHARS = 1500  # title + this much body per candidate document

# --- participation telemetry (review #5 ops-4 / ret-rerank-2 / val-1) ---------
# Which ranking system did THIS search measure? Thread-local so concurrent server
# threads cannot cross-talk (kbcore.search reads inline right after the rerank
# step; the eval sentinel replays the harness on one thread). CORRECTED
# (review #6): a single read observes only the LAST rerank on its thread — a
# harness-wide read after N cases reflects case N alone. The per-case picture
# is the ARMED TALLY below (reset_tally / outcome_tally): _note accumulates
# the final-when-noted outcomes so the sentinel never has to hook the harness.
_participation = threading.local()


def _note(
    outcome: str, top_relevance: float | None = None, scores: dict[int, float] | None = None
) -> None:
    _participation.outcome = outcome
    _participation.top_relevance = top_relevance
    _participation.scores = scores or {}
    # Armed-tally accumulation (review #6): 'active'/'fallback' are each FINAL
    # when noted — at most one of the two fires per search, and nothing renotes
    # after it. 'off' is entry/reset noise here; outcome_tally derives it.
    if outcome in ("active", "fallback"):
        tally = getattr(_participation, "tally", None)
        if tally is not None:
            tally[outcome] += 1


def reset_tally() -> None:
    """Arm/zero this thread's per-search outcome tally (review #6).

    The eval sentinel calls this right before replaying the golden set;
    ordinary production searches never arm it, so nothing accumulates outside
    an eval window."""
    _participation.tally = {"active": 0, "fallback": 0}


def outcome_tally(searches: int) -> dict[str, int]:
    """``{'active', 'fallback', 'off'}`` counts since :func:`reset_tally`.

    'off' is DERIVED as ``searches - active - fallback`` (floored at 0): every
    search finishes having noted at most one of 'active'/'fallback' (in
    rerank_fused/_scores), and a search that noted neither ended 'off' —
    reset_outcome, no URL, or nothing to reorder. ``searches`` is the number of
    searches the caller ran in the window (one per golden case). Unarmed reads
    return an all-derived-'off' tally rather than raising."""
    tally = dict(getattr(_participation, "tally", None) or {"active": 0, "fallback": 0})
    tally["off"] = max(0, int(searches) - tally["active"] - tally["fallback"])
    return tally


def last_outcome() -> str:
    """Most recent rerank participation in this thread: 'active'|'fallback'|'off'.

    'active' = the sidecar scored the window; 'fallback' = it was attempted and
    failed, fused order stood; 'off' = it did not participate (no URL configured,
    or nothing to reorder). Read per search by kbcore.search_misses.observe;
    the eval sentinel now reads the ARMED TALLY instead (review #6 — a single
    read after N harness cases reflects case N alone), still attribution from
    meta, not journald archaeology.
    """
    return getattr(_participation, "outcome", "off")


def last_scores() -> dict[int, float]:
    """``{item id: relevance}`` of this thread's last 'active' rerank, else empty.

    The relevance alone, without the advantages that :mod:`kbcore.rerank_prior` adds for the
    order: kbcore.recall leaves out what does not answer the prompt.
    """
    return getattr(_participation, "scores", {})


def last_top_relevance() -> float | None:
    """Top-1 relevance score of this thread's last 'active' rerank, else None.

    Consumed by kbcore.search_misses.observe for the thin-miss floor and the
    calibration-week score distribution (review #5 val-1).
    """
    return getattr(_participation, "top_relevance", None)


def reset_outcome() -> None:
    """Mark 'off' — kbcore.search calls this when the rerank leg does not run."""
    _note("off")


# Fixed pair for :func:`probe`: the first document answers the query, the second
# cannot. A healthy sidecar separates them by orders of magnitude (golden-pair
# sanity 0.99994 vs 3e-05); the known-bad GGUF mode scores everything uniformly
# (~e-23), so the probe checks DISCRIMINATION, not just HTTP 200.
_PROBE_QUERY = "wireguard handshake timeout fix"
_PROBE_DOCS = [
    "WireGuard handshake timeouts: check PersistentKeepalive and that the UDP "
    "port is reachable; an MTU mismatch also stalls the handshake.",
    "The bakery's sourdough starter needs feeding twice a day in summer.",
]


def _read_scores(response: httpx.Response, count: int) -> list[float]:
    """The sidecar may return the documents in any order. A missing score is no zero."""
    results = response.json()["results"]
    if len(results) != count:
        raise ValueError("wrong number of rerank scores")
    scores: dict[int, float] = {}
    for result in results:
        i, score = result["index"], result["relevance_score"]
        if type(i) is not int or not 0 <= i < count or i in scores:
            raise ValueError("invalid rerank index")
        if type(score) not in (int, float) or not math.isfinite(score):
            raise ValueError("invalid rerank score")
        scores[i] = score
    return [scores[i] for i in range(count)]


def probe() -> dict[str, bool | int | None]:
    """One fixed two-document sidecar probe: ``{'ok': bool, 'latency_ms': int|None}``.

    Fail-open and NEVER raises (Wave-F cross-package contract): the nightly
    consolidate tail step calls this into ``counts['rerank_probe']`` /
    ``counts['rerank_probe_ms']`` and the digest renders a positive-only line on
    failure. ``ok`` requires the relevant document to OUTSCORE the irrelevant
    one — a liveness-only check would miss the broken-GGUF uniform-score mode.
    With ``kb_rerank_url`` unset this reports failure without any HTTP call
    (callers gate on the setting). Never touches the per-search participation
    state above.
    """
    if not settings.kb_rerank_url:
        return {"ok": False, "latency_ms": None}
    try:
        t0 = time.monotonic()
        resp = httpx.post(
            f"{settings.kb_rerank_url.rstrip('/')}/v1/rerank",
            json={"model": "reranker", "query": _PROBE_QUERY, "documents": _PROBE_DOCS},
            timeout=settings.kb_rerank_timeout,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        resp.raise_for_status()
        scores = _read_scores(resp, len(_PROBE_DOCS))
        return {"ok": scores[0] > scores[1], "latency_ms": latency_ms}
    except Exception as e:  # noqa: BLE001 — the probe itself must be fail-open
        logger.warning("rerank probe failed (%s: %s)", e.__class__.__name__, e)
        return {"ok": False, "latency_ms": None}


# Warm-up bounds (review #9a EV-3): the sidecar's FIRST touches after a drain
# ran 780-1160 ms per task on 3/3 drain nights, pushing 5-batch golden queries
# over the 2 s timeout and measuring 15-22 of 52 cases on the fused order; the
# stall clears within ~60 s of use. Two consecutive probes under the target say
# it has cleared; the call and wall-clock caps keep a dead sidecar cheap.
WARMUP_TARGET_MS = 300
WARMUP_STREAK = 2
WARMUP_MAX_CALLS = 30
WARMUP_MAX_SECS = 60.0


def warm_up(
    target_ms: int = WARMUP_TARGET_MS,
    streak: int = WARMUP_STREAK,
    max_calls: int = WARMUP_MAX_CALLS,
    max_secs: float = WARMUP_MAX_SECS,
) -> dict[str, int | float | bool]:
    """Probe the sidecar until it answers fast, bounded: ``{'calls', 'secs', 'ok'}``.

    Measurement hygiene, not ranking code: the eval sentinel calls this BEFORE
    arming the tally so a first-touch stall is absorbed here instead of inside
    ``eval_mrr``. ``ok`` is True once ``streak`` consecutive probes both
    discriminate and come back under ``target_ms``; False when the caps hit
    first (a down sidecar, or a stall the caps could not outwait — the tally
    then says so). Fail-open like :func:`probe` and NEVER raises; with
    ``kb_rerank_url`` unset it returns zero calls without any HTTP. Never
    touches the per-search participation state.
    """
    t0 = time.monotonic()
    calls = 0
    fast = 0
    ok = False
    while settings.kb_rerank_url and calls < max_calls and time.monotonic() - t0 < max_secs:
        result = probe()
        calls += 1
        latency = result.get("latency_ms")
        if result.get("ok") and isinstance(latency, int) and latency < target_ms:
            fast += 1
            if fast >= streak:
                ok = True
                break
        else:
            fast = 0
    secs = round(time.monotonic() - t0, 1)
    if calls:
        logger.info(
            "rerank warm-up: %d probe(s) in %.1fs, %s", calls, secs, "ok" if ok else "NOT ok"
        )
    return {"calls": calls, "secs": secs, "ok": ok}


def _documents(conn, item_ids: list[int], evidence: dict[int, str] | None = None) -> dict[int, str]:
    """title + body-prefix per candidate, one parameterized query.

    ``evidence`` (search._rerank_evidence, gated on ``kb_rerank_use_chunk`` —
    code default OFF; this deployment's .env enabled it 2026-08-01 after the
    A/B, verified KB 6495) optionally supplies the best-matching CHUNK text per
    item to score INSTEAD of the body prefix. Absent/empty entries fall back to
    the body prefix, and with ``evidence=None`` every document is byte-identical
    to the pre-flag behaviour.
    """
    rows = conn.execute(
        "SELECT id, title, left(body, %s) FROM items WHERE id = ANY(%s)",
        (_DOC_BODY_CHARS, item_ids),
    ).fetchall()
    docs: dict[int, str] = {}
    for item_id, title, body in rows:
        chunk = evidence.get(item_id) if evidence else None
        docs[item_id] = f"{title}\n{chunk[:_DOC_BODY_CHARS] if chunk else body}"
    return docs


def _scores(query: str, documents: list[str]) -> list[float] | None:
    """Sidecar /v1/rerank call; None on ANY failure (fail-open)."""
    try:
        resp = httpx.post(
            f"{settings.kb_rerank_url.rstrip('/')}/v1/rerank",
            json={"model": "reranker", "query": query, "documents": documents},
            timeout=settings.kb_rerank_timeout,
        )
        resp.raise_for_status()
        return _read_scores(resp, len(documents))
    except Exception as e:  # noqa: BLE001 — reranking must never fail a search
        # 'fallback' marks the search as measured on the FUSED order (review #5
        # ops-4): the WARNING below lives in <36h journald retention, so the
        # durable record of "which ranking system ran" is this marker, read by
        # search_misses.observe and the eval sentinel via last_outcome().
        _note("fallback")
        logger.warning(
            "rerank sidecar unavailable/failed (%s: %s); fused order stands",
            e.__class__.__name__,
            e,
        )
        return None


def rerank_fused(
    conn,
    query: str,
    fused: list[tuple[int, float, str]],
    top_n: int,
    evidence: dict[int, str] | None = None,
    boost_project: str | None = None,
) -> list[tuple[int, float, str]]:
    """Reorder the top ``top_n`` fused candidates by cross-encoder relevance and the small
    advantages of :mod:`kbcore.rerank_prior`.

    Returns ``fused`` unchanged on any failure or when there is nothing to reorder. The
    tail beyond ``top_n`` is never touched. ``evidence`` is the optional chunk text per
    item that is scored instead of the body prefix (:func:`_documents`).

    Participation telemetry: entry marks 'off'; a failed sidecar call marks
    'fallback' (in :func:`_scores`); success marks 'active' with the top-1
    relevance score (see :func:`last_outcome` / :func:`last_top_relevance`).
    """
    _note("off")  # not attempted yet; early returns leave it that way
    if top_n < 2 or len(fused) < 2:
        return fused
    ordered = sorted(fused, key=lambda t: -t[1])
    head, tail = ordered[:top_n], ordered[top_n:]
    docs_by_id = _documents(conn, [t[0] for t in head], evidence)
    if len(docs_by_id) < 2:
        return fused
    ranked_ids = [t[0] for t in head if t[0] in docs_by_id]
    scores = _scores(query, [docs_by_id[i] for i in ranked_ids])
    if scores is None:
        return fused
    _note("active", max(scores), dict(zip(ranked_ids, scores, strict=True)))
    by_id = {t[0]: t for t in head}
    rerank_order = rerank_prior.order(conn, ranked_ids, scores, boost_project)
    rerank_order += [t[0] for t in head if t[0] not in docs_by_id]  # doc-less keep rank
    # Reassign the window's own fused scores to the new order (see module docstring), strictly
    # decreasing: equal RRF scores are common, and _to_hits would re-sort a tie by recency.
    window_scores = sorted((t[1] for t in head), reverse=True)
    new_head, floor = [], math.inf
    for item_id, score in zip(rerank_order, window_scores, strict=True):
        floor = min(score, math.nextafter(floor, -math.inf))
        new_head.append((item_id, floor, by_id[item_id][2]))
    return new_head + tail
