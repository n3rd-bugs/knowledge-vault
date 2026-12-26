"""kbcore.consolidation — service functions for the nightly refinement pass (§7.3).

The SQL for dedupe / summary / staleness / contradiction lives here; the worker
(kbworker.consolidate) only orchestrates. Every write honors the invariants:
raw item bodies are never edited (Invariant 1), automation only flips ``status``
and never deletes rows (Invariant 5). Which items are near each other is found in
:mod:`kbcore.lead_pairs`.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import psycopg

from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import NotFound
from kbcore.ingest import ingest_in
from kbcore.lead_pairs import lead_pairs
from kbcore.quote_rules import changed_fact
from kbcore.review import queue_review_in
from kbcore.review_apply_rails import contested_items
from kbcore.summary_need import (  # noqa: F401 — which topics: the step reaches it from here
    SUMMARY_EXCLUDING_META,
    UNUSED,
    retire_summary,
    tags_needing_summary,
)
from kbcore.supersede import supersede
from kbcore.triage_sql import sql_worth_a_yes


def last_consolidation_at() -> datetime | None:
    """created_at of the most recent kb-system CONSOLIDATION report — the "since
    last run" mark for the nightly summarize step.

    Requires ``meta->>'consolidation' = 'true'``: deep-search (and any manual
    ``kb_save``) also writes ``type='report'`` items WITHOUT that marker, and
    matching on type alone let such a report poison ``since`` so the next
    nightly missed items saved between the real consolidation and the foreign
    report (KB item 942 §2). Returns None when no consolidation report exists
    (genuine first run — the summarize step then floors ``since`` to the epoch).
    """
    with connect() as conn:
        row = conn.execute(
            "SELECT max(created_at) FROM items "
            "WHERE project = 'kb-system' AND type = 'report' "
            "  AND meta->>'consolidation' = 'true'"
        ).fetchone()
    return row[0] if row and row[0] else None


EVAL_BASELINE_LOOKBACK = 30  # reports scanned back for the last completed eval


def previous_eval_metrics() -> dict[str, float] | None:
    """Eval hit@5/MRR from the newest kb-system report that actually COMPLETED an
    eval (``meta.eval_status == 'ok'``), scanning back a bounded window.

    The search-quality sentinel compares each run against this. Reading only the
    single newest report was fragile (review finding): one errored/skipped/disabled
    night — or ANY interleaved ``type='report'`` item (a deep-search save, a manual
    kb_save) — carries no ok metrics and used to wipe the baseline, blinding the
    sentinel to a regression that merged that same day. We now walk back over
    non-ok/foreign reports (up to :data:`EVAL_BASELINE_LOOKBACK`) to the last real
    baseline. Returns None only when NO recent report carries a completed eval
    (genuine first run), so the first successful eval just establishes a baseline.
    """
    with connect() as conn:
        rows = conn.execute(
            "SELECT meta FROM items WHERE project = 'kb-system' AND type = 'report' "
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            (EVAL_BASELINE_LOOKBACK,),
        ).fetchall()
    for (meta,) in rows:
        if not isinstance(meta, dict) or meta.get("eval_status") != "ok":
            continue
        try:
            return {"hit_at_5": float(meta["eval_hit_at_5"]), "mrr": float(meta["eval_mrr"])}
        except (KeyError, TypeError, ValueError):
            continue
    return None


def duplicate_pairs(project: str, threshold: float) -> list[tuple[int, int, float]]:
    """Active-item pairs with lead-chunk cosine >= ``threshold`` (dedupe candidates)."""
    return lead_pairs(project, threshold, 2.0)  # 2.0 ⇒ no upper bound (cosine ≤ 1)


def contradiction_pairs(
    project: str, low: float = 0.80, high: float = 0.95, limit: int | None = None
) -> list[tuple[int, int, float]]:
    """Active-item pairs with lead-chunk cosine in ``[low, high)`` (near-but-not-dup),
    MINUS every pair already judged at the current embed model (migration 017).

    ``limit`` is the caller's remaining per-night judging budget.
    """
    return lead_pairs(project, low, high, skip_judged=True, limit=limit)


def record_pair_judgement(a_id: int, b_id: int, verdict: bool) -> bool:
    """Remember that this pair was judged at the CURRENT embed model. INSERT-only.

    Written the moment the judge gives a True/False verdict (None is never memorized,
    KB 55589), so a cut step loses at most the pair in flight instead of the whole
    night's judging. ``ON CONFLICT DO NOTHING`` keeps this purely additive
    (Invariant 5): a verdict is never updated or deleted, and the memory is
    invalidated only by re-embedding under a new model, which changes the key.
    Returns True when a new row landed.
    """
    lo, hi = (a_id, b_id) if a_id <= b_id else (b_id, a_id)
    with transaction() as conn:
        row = conn.execute(
            """
            INSERT INTO contradiction_judgements (a_id, b_id, embed_model, verdict)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (a_id, b_id, embed_model) DO NOTHING
            RETURNING a_id
            """,
            (lo, hi, settings.kb_embed_model, verdict),
        ).fetchone()
    return row is not None


def active_projects() -> list[str]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT project FROM items WHERE status = 'active' ORDER BY project"
        ).fetchall()
    return [r[0] for r in rows]


def item_ranks(item_ids: list[int]) -> dict[int, tuple[int, datetime, int]]:
    """Canonical-selection key per item: (0 if verified else 1, created_at, id).

    Oldest verified wins; else oldest overall — smallest key is canonical.
    """
    if not item_ids:
        return {}
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT i.id, COALESCE(s.trust, 'verified'), i.created_at
            FROM items i LEFT JOIN sources s ON s.id = i.source_id
            WHERE i.id = ANY(%s)
            """,
            (item_ids,),
        ).fetchall()
    return {r[0]: (0 if r[1] == "verified" else 1, r[2], r[0]) for r in rows}


# Trust ranking for the summary provenance stamp: the WEAKEST source governs.
_TRUST_RANK = {"verified": 2, "unverified": 1}


def active_items_with_tag(project: str, tag: str) -> list[dict[str, Any]]:
    """Source items (id/title/body/trust) feeding a topic summary — never summaries.

    ``status = 'active'`` already keeps quarantined ('pending') and rejected
    ('archived') extractions out (verified 2026-07-26 — unchanged).

    FIX 5 (audit 2026-07-26) adds a CONTENT exclusion: an item that the pipeline
    itself flagged is not fit to be restated as a topic conclusion. Summaries are
    read as authoritative — one audited summary even ADDED a fabrication on top of
    unverified leaves — so an item carrying ``meta.unresolved_refs`` (invented
    identifiers, kbcore.ref_check) or an aspirational marker never feeds one. The
    item stays fully active and searchable; only its promotion into a synthesized
    conclusion is blocked. ``jsonb_exists`` is used instead of the ``?`` operator
    so the key name rides as a normal parameter (Invariant 2: parameterized SQL).
    """
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT i.id, i.title, i.body, COALESCE(s.trust, 'verified')
            FROM items i LEFT JOIN sources s ON s.id = i.source_id
            WHERE i.project = %s AND i.status = 'active'
              AND i.type NOT IN ('summary', 'report') AND %s = ANY(i.tags)
              AND NOT jsonb_exists_any(COALESCE(i.meta, '{}'::jsonb), %s)
            ORDER BY i.id
            """,
            (project, tag, list(SUMMARY_EXCLUDING_META)),
        ).fetchall()
    return [{"id": r[0], "title": r[1], "body": r[2], "trust": r[3]} for r in rows]


def _min_source_trust(conn: psycopg.Connection, item_ids: list[int]) -> str:
    """The WEAKEST trust across a summary's sources ('unverified' when unknown).

    A summary is only as good as its worst leaf, and the audit found summaries
    built from unverified extractions being read as authoritative. Stamping the
    minimum makes that visible at retrieval time instead of implicit.
    """
    if not item_ids:
        return "unverified"
    rows = conn.execute(
        """
        SELECT COALESCE(s.trust, 'verified') FROM items i
        LEFT JOIN sources s ON s.id = i.source_id
        WHERE i.id = ANY(%s)
        """,
        (item_ids,),
    ).fetchall()
    if not rows:
        return "unverified"
    return min((r[0] for r in rows), key=lambda t: _TRUST_RANK.get(t, 0))


def open_review_count() -> int:
    """Unresolved review-queue rows — a report metric."""
    with connect() as conn:
        row = conn.execute("SELECT count(*) FROM review_queue WHERE resolved = false").fetchone()
    return int(row[0])


def item_pair_texts(a_id: int, b_id: int) -> tuple[tuple[str, str], tuple[str, str]]:
    """(title, body) for two items — fed to the contradiction judge."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, title, body FROM items WHERE id = ANY(%s)", ([a_id, b_id],)
        ).fetchall()
    by_id = {r[0]: (r[1], r[2]) for r in rows}
    if a_id not in by_id or b_id not in by_id:
        raise NotFound(f"item pair {a_id}/{b_id} not found")
    return by_id[a_id], by_id[b_id]


def documents_among(item_ids: Iterable[int]) -> set[int]:
    """Those of these notes that are documents of a repository."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT i.id FROM items i JOIN sources s ON s.id = i.source_id "
            "WHERE i.id = ANY(%s) AND s.kind = 'git'",
            (list(item_ids),),
        ).fetchall()
    return {id_ for (id_,) in rows}


def another_fact(a_id: int, b_id: int) -> bool:
    """Whether two notes that look alike differ in a number or a negation. The title of a
    document is its path, and a number in that says nothing (adr/0007.md): there the texts count."""
    (a_title, a), (b_title, b) = item_pair_texts(a_id, b_id)
    if not documents_among([a_id, b_id]):
        a, b = f"{a_title}\n{a}", f"{b_title}\n{b}"
    return changed_fact(a, b) is not None


# Below: write service functions (each in its own transaction).
def mark_duplicate(dup_id: int, canonical_id: int) -> bool:
    """Flag ``dup_id`` as a duplicate of ``canonical_id`` (Invariant 5: no delete).

    Both must still be active. The copy is fresh evidence as of its creation,
    even when the two are folded much later.
    """
    with transaction() as conn:
        statuses = dict(
            conn.execute(
                "SELECT id, status FROM items WHERE id IN (%s, %s) ORDER BY id FOR UPDATE",
                (dup_id, canonical_id),
            ).fetchall()
        )
        if dup_id not in statuses:
            raise NotFound(f"item {dup_id} does not exist")
        if dup_id == canonical_id or statuses.get(canonical_id) != "active":
            return False
        row = conn.execute(
            "UPDATE items SET status = 'duplicate', updated_at = now() "
            "WHERE id = %s AND status = 'active' RETURNING project, created_at",
            (dup_id,),
        ).fetchone()
        if row is None:
            return False
        project, created_at = row
        conn.execute(
            "UPDATE items SET updated_at = GREATEST(updated_at, %s) WHERE id = %s",
            (created_at, canonical_id),
        )
        conn.execute(
            """
            INSERT INTO relations (project, src_kind, src_id, rel, dst_kind, dst_id)
            VALUES (%s, 'item', %s, 'derived_from', 'item', %s)
            ON CONFLICT DO NOTHING
            """,
            (project, dup_id, canonical_id),
        )
    return True


def _prior_summaries(project: str, topic: str, exclude: int) -> list[int]:
    """The active MACHINE summaries of a topic. A verified one is what a person confirmed or
    corrected: it stays beside the new text."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT i.id FROM items i LEFT JOIN sources s ON s.id = i.source_id
            WHERE i.project = %s AND i.type = 'summary' AND i.status = 'active'
              AND i.meta->>'topic' = %s AND i.id <> %s
              AND COALESCE(s.trust, 'verified') <> 'verified'
            ORDER BY i.id
            """,
            (project, topic, exclude),
        ).fetchall()
    return [r[0] for r in rows]


def create_summary(project: str, topic: str, body: str, source_item_ids: list[int]) -> int:
    """Create a NEW type='summary' item and supersede any prior machine one for the topic.

    Fresh chunked+embedded item (trust='unverified' — auto-generated), linked
    ``derived_from`` to every source id; a prior active summary for the same
    (project, topic) is superseded, never edited (Invariant 1), unless it is verified
    (:func:`_prior_summaries`). The timestamped source uri makes the refresh a new item
    even if the body is byte-identical.

    FIX 5 (audit 2026-07-26): the summary carries its PROVENANCE — ``source_ids``
    and ``source_trust``, the MINIMUM trust across those sources. Summaries built
    from unverified leaves were being read as authoritative (one restated a
    fabricated response contract as "Testing confirmed"), and the summary's own
    ``trust='unverified'`` did not distinguish "auto-generated from verified
    knowledge" from "auto-generated from unreviewed extractions". Now it does.
    """
    ts = datetime.now(UTC)
    # A namespace-only topic ('lang:python', 'tool:docker') titles the summary
    # 'Summary — lang:python', which reads as noise and leaked 213 such items into
    # the corpus (cleaned 2026-08-04). Strip the namespace prefix for the TITLE;
    # the topic itself is unchanged everywhere else it is used.
    _ns, _sep, _rest = topic.partition(":")
    title_topic = _rest if _sep and " " not in _ns else topic
    ids = list(dict.fromkeys(source_item_ids))
    with transaction() as conn:
        new_id = ingest_in(
            conn,
            project,
            "summary",
            f"Summary — {title_topic}",
            body,
            kind="chat",
            uri=f"summary:{project}:{topic}:{ts.isoformat()}",
            trust="unverified",
            tags=[topic],
            meta={
                "topic": topic,
                "consolidation": True,
                "extractor": settings.kb_extract_model,
                "source_ids": ids,
                "source_trust": _min_source_trust(conn, ids),
            },
        )
        if new_id is None:  # unreachable with the timestamped uri, but be explicit
            raise NotFound("summary source collided unexpectedly")
        for sid in ids:
            conn.execute(
                """
                INSERT INTO relations (project, src_kind, src_id, rel, dst_kind, dst_id)
                VALUES (%s, 'item', %s, 'derived_from', 'item', %s)
                ON CONFLICT DO NOTHING
                """,
                (project, new_id, sid),
            )
    # Supersede prior summaries in a follow-up txn (self-healing if interrupted:
    # the next run supersedes any stragglers down to the newest).
    for old_id in _prior_summaries(project, topic, exclude=new_id):
        supersede(old_id, new_item_id=new_id, reason="consolidation refresh")
    return new_id


def archive_stale(before: datetime) -> int:
    """Archive active knowledge items untouched since ``before`` (Invariant 5).

    Stale = created_at AND updated_at predate ``before`` with no access_log entry
    at/after ``before``. Summary/report items are exempt (consolidation output,
    not aging source knowledge). Only ``status`` changes (Invariant 1), and
    ``meta.archived`` says why, as :func:`kbcore.items.archive_item` does.
    """
    contested = list(contested_items())
    with transaction() as conn:
        rows = conn.execute(
            f"""
            UPDATE items SET status = 'archived', updated_at = now(),
                   meta = meta || jsonb_build_object('archived', jsonb_build_object(
                       'at', %(at)s::text, 'reason', %(why)s::text))
            WHERE status = 'active'
              AND type NOT IN ('summary', 'report')
              AND created_at < %(before)s AND updated_at < %(before)s
              AND id <> ALL(%(contested)s)
              AND NOT EXISTS (
                  SELECT 1 FROM review_queue rq
                  WHERE rq.item_id = items.id AND NOT rq.resolved AND {sql_worth_a_yes()}
              )
              AND NOT EXISTS (
                  SELECT 1 FROM access_log al
                  WHERE al.item_id = items.id AND al.ts >= %(before)s
              )
            RETURNING id
            """,
            {
                "before": before,
                "at": datetime.now(UTC).isoformat(),
                "why": UNUSED,
                "contested": contested,
            },
        ).fetchall()
    return len(rows)


def record_contradiction(a_id: int, b_id: int, evidence: int | None = None) -> bool:
    """Record ``a -contradicts-> b`` + queue it for review. Idempotent (no re-queue).

    Never auto-supersedes (§7.3 step 3). Returns True only when this is a newly
    recorded contradiction; a repeat pair is a no-op so re-runs don't pile up
    review-queue rows.
    """
    with transaction() as conn:
        proj = conn.execute("SELECT project FROM items WHERE id = %s", (a_id,)).fetchone()
        if proj is None:
            raise NotFound(f"item {a_id} does not exist")
        row = conn.execute(
            """
            INSERT INTO relations (project, src_kind, src_id, rel, dst_kind, dst_id, evidence_item)
            VALUES (%s, 'item', %s, 'contradicts', 'item', %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING id
            """,
            (proj[0], a_id, b_id, evidence),
        ).fetchone()
        if row is None:
            return False  # already recorded — idempotent
        queue_review_in(conn, a_id, "contradiction", {"a_id": a_id, "b_id": b_id})
    return True
