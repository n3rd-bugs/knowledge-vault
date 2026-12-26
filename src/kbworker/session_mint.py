"""kbworker.session_mint — the verbatim-quote gate and the minting of extracted items
(ingest + review row).

Split from :mod:`kbworker.sessions` (mechanical move, 2026-12-22) to make room under the
300-line ratchet; nothing changed. :mod:`kbworker.sessions` re-imports every name, and a call
to a name that tests patch on :mod:`kbworker.sessions` goes through that module at call time,
so the patch still takes effect.
"""

from __future__ import annotations

from typing import Any

from kbcore import extract_hygiene, quote_rules
from kbcore.db import transaction
from kbcore.extract_hygiene import Hygiene
from kbcore.ingest import ingest_in
from kbcore.models import ITEM_TYPES
from kbcore.quote_modality import is_aspirational
from kbcore.quote_repair import find_span
from kbcore.scrub import scrub
from kbcore.session_records import without_question

MAX_GATE_REASONS = 20  # rejection/skip reasons kept in review_queue.detail


def _record_reason(sink: list[dict[str, str]], item: dict[str, Any], reason: str) -> None:
    """Append one auditable (title, reason) pair, bounded and SEC-2 scrubbed.

    The title comes from the MODEL, so it gets the same scrub as any stored
    text — a secret must not become searchable via a rejection record either.
    """
    if len(sink) >= MAX_GATE_REASONS:
        return
    title, _ = scrub(str(item.get("title") or "")[:80])
    sink.append({"title": title, "reason": reason})


def gate_quotes(
    raw_items: list[dict[str, Any]], text: str, min_ratio: float
) -> tuple[list[tuple[dict[str, Any], dict[str, Any] | None]], int, list[dict[str, str]]]:
    """SEC-3 quote gate + the MODALITY gate: exact substring → grounded; near-miss
    → ONE fuzzy relocation attempt (repaired: the LOCATED span replaces the model
    quote, unless a number or a negation differs); a quote that is too short to prove
    anything (:mod:`kbcore.quote_rules`) or states INTENT rather than observation →
    rejected; anything else is dropped and counted.

    Returns ``(survivors, rejected, rejections)`` where each survivor is
    ``(item, repair)`` — ``repair`` is None for exact quotes, else the audit
    record ``{"ratio": r, "model_quote": <original, scrubbed at store time>}`` —
    and ``rejections`` is the bounded, scrubbed ``[{title, reason}]`` audit trail
    that rides the review-queue detail. This is THE quote gate, shared by pipeline
    v1 and the WP-B2 ensemble (kbworker.ensemble) so the two paths can never drift.

    MODALITY (FIX 1, audit 2026-07-26): verbatim-substring grounding proves a
    quote was SAID, not that it was OBSERVED. A session's plan ("Ensure the hook
    returns a JSON response", "**Expected Results**: …") grounds perfectly and was
    stored as established fact — item 1073 asserted a ``{"status":"ok"}`` response
    contract present in NO code path, which consolidation then restated as
    "Testing confirmed". :func:`kbcore.quote_modality.is_aspirational` runs on the
    FINAL (exact or repaired) span, so a repair can neither introduce nor launder
    a plan quote, and a hit rejects the item exactly like an ungrounded one.
    """
    from kbworker import sessions

    survivors: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    rejections: list[dict[str, str]] = []
    rejected = 0
    for it in raw_items:
        quote = it.get("quote")
        if not isinstance(quote, str) or not quote:
            rejected += 1  # SEC-3: no grounding quote at all
            sessions._record_reason(rejections, it, "no grounding quote")
            continue
        if quote_rules.points_nowhere(quote, f"{it.get('title') or ''}\n{it.get('body') or ''}"):
            rejected += 1
            sessions._record_reason(rejections, it, "quote too short to prove anything")
            continue
        repair: dict[str, Any] | None = None
        if quote in text:
            final = quote
        else:
            located = find_span(quote, text, min_ratio) if min_ratio > 0 else None
            if located is None:
                rejected += 1  # SEC-3: ungrounded and unrepairable — dropped
                sessions._record_reason(rejections, it, "ungrounded quote (unrepairable)")
                continue
            span, ratio = located
            # The LOCATED span IS a verbatim substring of the transcript, so the
            # item proceeds without weakening SEC-3; the model's near-miss is kept
            # only as audit metadata (scrubbed at store time — SEC-2 applies to
            # hallucinated text too).
            final = quote_rules.true_span(span, quote, text)
            if changed := quote_rules.changed_fact(quote, final):
                rejected += 1  # the note was written from the model's version
                sessions._record_reason(rejections, it, f"the quote changes {changed}")
                continue
            repair = {"ratio": round(ratio, 4), "model_quote": quote}
        whole = quote_rules.whole_passage(final, text)
        if whole is None:
            rejected += 1
            sessions._record_reason(rejections, it, "the quote leaves out a negation or a digit")
            continue
        final = whole
        modality = is_aspirational(without_question(final))
        if modality is not None:
            rejected += 1  # FIX 1: grounded, but a PLAN — never established fact
            sessions._record_reason(rejections, it, f"aspirational quote — {modality}")
            continue
        survivors.append((it if final == quote else {**it, "quote": final}, repair))
    return survivors, rejected, rejections


def _ingest_and_queue(
    *,
    project: str,
    type_: str,
    title: str,
    body: str,
    uri: str,
    tags: list[str],
    meta: dict[str, Any],
    code_ref: dict[str, str] | None,
    raw: bytes,
    detail: dict[str, Any],
) -> int | None:
    """Insert the unverified item AND its review-queue row in ONE transaction.

    A crash between the two inserts must never leave an unverified extraction
    that is invisible to review (review finding).
    """
    from kbworker import sessions

    with transaction() as conn:
        item_id = ingest_in(
            conn,
            project,
            type_,
            title,
            body,
            kind="session",
            uri=uri,
            trust="unverified",
            tags=tags,
            meta=meta,
            code_ref=code_ref,
            raw_content=raw,
        )
        if item_id is not None:
            sessions.queue_review_in(conn, item_id, "unverified_extraction", detail)
    return item_id


def _mint_entries(
    entries: list[dict[str, Any]],
    *,
    project: str,
    uri: str,
    text: str,
    code_ref: dict[str, str] | None,
    branch: str | None,
    extra_meta: dict[str, Any] | None,
    base_detail: dict[str, Any],
    gate_rejections: list[dict[str, str]],
) -> int:
    """Apply the post-extraction hygiene chokepoint, then ingest the survivors.

    ONE mint path for pipeline v1 AND the WP-B2 ensemble (each entry is
    ``{item, repair, meta_seed}``; ``meta_seed`` carries the per-pipeline meta —
    v1's extractor name, or the ensemble's model + ``extraction_pipeline``), so
    the audit fixes can never apply to only one of the two paths — the same
    no-drift property :func:`gate_quotes` gives the quote gate.

    Every rule lives in :func:`kbcore.extract_hygiene.evaluate` (project reroute,
    tag-bleed, unresolved refs, phantom code_ref, noise skip). TWO PASSES on
    purpose: the run-level counts (noise skips, quote rejections) must be
    identical on every review row this window writes, so all verdicts are computed
    before the first row is inserted. Returns the number of items saved.
    """
    from kbworker import drainstats, sessions

    raw = text.encode("utf-8")
    planned: list[tuple[dict[str, Any], Hygiene, str, str, str]] = []
    skipped: list[dict[str, str]] = []
    for entry in entries:
        it = entry["item"]
        type_ = it.get("type") if it.get("type") in ITEM_TYPES else "note"
        title = (it.get("title") or "").strip() or "session note"
        body = (it.get("body") or "").strip()
        if not body:
            continue
        tags = [t for t in (it.get("tags") or []) if isinstance(t, str)]
        hygiene = extract_hygiene.evaluate(
            project=project,
            title=title,
            body=body,
            tags=tags,
            code_ref=code_ref,
            sender=(extra_meta or {}).get("submitted_by"),
        )
        if hygiene.noise_reason is not None:
            sessions._record_reason(skipped, it, hygiene.noise_reason)
            continue
        planned.append((entry, hygiene, type_, title, body))

    detail = dict(base_detail)
    if gate_rejections:
        detail["quote_rejections"] = gate_rejections
    if skipped:
        detail["noise_skipped"] = len(skipped)
        detail["noise_detail"] = skipped

    saved = known = 0
    for entry, hygiene, type_, title, body in planned:
        it, repair = entry["item"], entry["repair"]
        # Scrub the quote before storing it in meta: a secret in the source must
        # not become searchable via meta.quote (SEC-2). Grounding already
        # validated the pre-scrub quote against the text.
        scrubbed_quote, _ = scrub(it["quote"])
        meta: dict[str, Any] = {"quote": scrubbed_quote, **entry["meta_seed"]}
        if repair is not None:
            # Same scrub for the ORIGINAL model quote: a secret in a hallucinated
            # quote must not become searchable either (SEC-2).
            scrubbed_model_quote, _ = scrub(repair["model_quote"])
            meta["quote_repair"] = {
                "ratio": repair["ratio"],
                "model_quote": scrubbed_model_quote,
            }
        if branch:
            meta["branch"] = branch
        # rerouted_from / kb_tooling / dropped_tags / unresolved_refs
        meta.update(hygiene.meta())
        for k, v in (extra_meta or {}).items():
            meta.setdefault(k, v)  # provenance stamp (kb reprocess); pipeline keys win
        item_detail = detail
        if hygiene.unresolved_refs:
            # FIX 2: the reviewer AND the triage LLM must see the invented
            # identifiers; the item itself is kept intact (flag, never destroy).
            item_detail = {**detail, "unresolved_refs": list(hygiene.unresolved_refs)}
        item_id = sessions._ingest_and_queue(
            project=hygiene.project,
            type_=type_,
            title=title,
            body=body,
            uri=uri,
            tags=hygiene.tags,
            meta=meta,
            code_ref=hygiene.code_ref,
            raw=raw,
            detail=item_detail,
        )
        if item_id is not None:
            saved += 1
        else:
            known += 1
    drainstats.note_yield(saved, known)
    return saved
