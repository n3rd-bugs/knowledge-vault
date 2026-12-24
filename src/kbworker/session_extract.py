"""kbworker.session_extract — extraction orchestration (extract_and_ingest) and the
ensemble report.

Split from :mod:`kbworker.sessions` (mechanical move, 2026-12-22) to make room under the
300-line ratchet; nothing changed. :mod:`kbworker.sessions` re-imports every name, and a call
to a name that tests patch on :mod:`kbworker.sessions` goes through that module at call time,
so the patch still takes effect.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from kbcore import guide_prompt, llm, project_guide
from kbcore.config import settings

if TYPE_CHECKING:
    from kbworker.judging import EnsemblePlan


def _guide(project: str, given: str | None) -> str:
    return project_guide.for_prompt(project) if given is None else given


def extract_and_ingest(
    text: str,
    project: str,
    uri: str,
    code_ref: dict[str, str] | None = None,
    branch: str | None = None,
    extractor=None,
    extra_detail: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
    pre_extracted: dict | None = None,
    planned: EnsemblePlan | None = None,
    primary_alive_elsewhere: bool = False,
    guide: str | None = None,
) -> tuple[int, int]:
    """Extract → quote-validate/repair → ingest, the core shared by file + queue paths.

    ``extra_detail`` reaches only the review-queue row's detail; ``extra_meta``
    keys are additionally stamped into each saved ITEM's meta (setdefault —
    pipeline-owned keys always win) so provenance like ``reprocessed_from``
    (kbcore.reprocess) survives on the item after the review row resolves.

    Runs ``extractor`` (the 14B) on ``text`` and keeps items whose ``quote`` is a
    verbatim substring (SEC-3/ARCH-2). A quote that fails the exact check gets ONE
    fuzzy-relocation attempt (:func:`kbcore.quote_repair.find_span`, measured
    survival 46%→92%); on success the item proceeds with the LOCATED span — itself
    a verbatim substring, so SEC-3 holds by construction — and ``meta.quote_repair``
    records the ratio plus the scrubbed original model quote for audit. Kill
    switch: ``kb_quote_repair_min_ratio=0`` (unrepaired quotes reject as before).
    Survivors ingest as unverified ``session`` items with a scrubbed ``meta.quote``
    and a review-queue row. Returns ``(saved, rejected)``. The extractor defaults
    to ``llm.extract_items`` resolved at CALL time (so tests can monkeypatch it),
    and is a parameter so callers own when the GPU runs — enqueue never calls it,
    only the nightly drain.

    Pipeline v2 ensemble (WP-B2): with ``kb_extract_ensemble`` EMPTY (the
    default) this is pipeline v1 exactly as above — no ensemble code runs or is
    even imported. Non-empty + ``kb_ensemble_shadow`` (default true): v1 ingests
    as today, then the ensemble computes and LOGS its counts, writing nothing
    (any shadow failure is swallowed — it must never affect v1's outcome).
    Non-empty + shadow false: the ensemble REPLACES v1 — survivors ingest via
    :func:`ingest_ensemble_report` and ``extractor`` is ignored (the ensemble
    owns model selection).

    ``planned`` is the COHORT hand-off (2026-07-29). This function is the one
    that welds "judge" to "write", so the drain cannot batch judging across jobs
    unless it can pause a job at the judge boundary: it hands over an
    :class:`~kbworker.judging.EnsemblePlan` whose judgements have ALREADY been
    executed model-major with the rest of the cohort, and only PASS TWO + ingest
    run here. Same threading precedent as ``pre_extracted``, one level deeper.
    A plan that does not match this call's project/uri is IGNORED (never trusted)
    — ingesting job A's survivors under job B's uri, with B's transcript stored
    as their raw, is the one cross-job corruption this split could cause.

    ``primary_alive_elsewhere`` rides shotgun with ``pre_extracted`` (review #3
    P1, KB 19663): the drain's per-job fallback re-plans from the SAME prefetch,
    so it must carry the same cohort-wide liveness knowledge or a content-
    deterministic per-text primary failure re-launders into the connectivity
    defer path here. See :func:`kbworker.ensemble.plan_ensemble`.

    ``guide`` is what the models are told about the project beside the text
    (:mod:`kbcore.guide_prompt`), ``""`` for nothing. None = the project's own guide,
    looked up when a model is asked: for what the owner starts by hand.
    """
    from kbworker import sessions

    ensemble_on = bool(settings.extract_ensemble)
    if ensemble_on and not settings.kb_ensemble_shadow:
        from kbworker import ensemble  # lazy: the v1 path must not depend on it

        report = None
        if planned is not None:
            if planned.partial.get("uri") == uri and planned.partial.get("project") == project:
                report = ensemble.finish_ensemble(planned)
            else:
                sessions.logger.warning(
                    "ignoring a mis-keyed ensemble plan (plan uri=%r project=%r) for %r",
                    planned.partial.get("uri"),
                    planned.partial.get("project"),
                    uri,
                )
        if report is None:
            report = ensemble.run_ensemble(
                text,
                project,
                uri,
                code_ref=code_ref,
                branch=branch,
                extra_detail=extra_detail,
                pre_extracted=pre_extracted,
                primary_alive_elsewhere=primary_alive_elsewhere,
                **guide_prompt.argument(_guide(project, guide)),
            )
        return sessions.ingest_ensemble_report(report, text, extra_meta=extra_meta)

    if extractor is None:
        extractor = llm.extract_items
    guide = _guide(project, guide)
    told = guide_prompt.argument(guide)
    raw_items = extractor(text, **told)
    # (item, repair) pairs: repair is None for exact quotes, else the audit record
    # {"ratio": r, "model_quote": <original, scrubbed at store time>}.
    survivors, rejected, rejections = sessions.gate_quotes(
        raw_items, text, settings.kb_quote_repair_min_ratio
    )
    seed: dict[str, Any] = {"extractor": settings.kb_extract_model}
    if guide:
        seed["extraction_pipeline"] = guide_prompt.stamp(guide)
    saved = sessions._mint_entries(
        [{"item": it, "repair": repair, "meta_seed": seed} for it, repair in survivors],
        project=project,
        uri=uri,
        text=text,
        code_ref=code_ref,
        branch=branch,
        extra_meta=extra_meta,
        base_detail={"rejected_count": rejected, **(extra_detail or {})},
        gate_rejections=rejections,
    )

    if ensemble_on:  # shadow mode: v1 stood above; compute + LOG only, write nothing
        from kbworker import ensemble

        try:
            report = ensemble.run_ensemble(
                text,
                project,
                uri,
                code_ref=code_ref,
                branch=branch,
                extra_detail=extra_detail,
                **told,
            )
            ensemble.record_shadow(report, v1_saved=saved)
        except Exception:  # noqa: BLE001 — shadow must never affect v1's outcome
            sessions.logger.exception("ensemble shadow run failed; v1 result stands")
    return saved, rejected


def read_windows(
    text: str, project: str, uri: str, *, extra_detail: dict[str, Any] | None = None, **how: Any
) -> tuple[int, int]:
    """:func:`extract_and_ingest` for a text of any length, one window after the other.

    For what the owner starts by hand (`kb ingest-session`, `kb reprocess`), cut as the
    nightly pass cuts it. In one call Ollama would silently drop all but the end of a long
    text, and the whole of it would count as read (:mod:`kbworker.windows`).
    """
    from kbworker import sessions
    from kbworker.windows import _fit_windows

    windows = _fit_windows(text)
    saved = rejected = 0
    for i, window in enumerate(windows):
        part = {"window": i, "windows": len(windows)} if len(windows) > 1 else {}
        detail = {**(extra_detail or {}), **part}
        new, refused = sessions.extract_and_ingest(window, project, uri, extra_detail=detail, **how)
        saved, rejected = saved + new, rejected + refused
    return saved, rejected


def ingest_ensemble_report(
    report: dict[str, Any], text: str, *, extra_meta: dict[str, Any] | None = None
) -> tuple[int, int]:
    """Live-mode ensemble ingest: survivors flow through the SAME path as v1.

    Same :func:`_ingest_and_queue` transaction (trust='unverified' + review row),
    same scrub-before-store rules for the quote and the repaired model quote
    (SEC-2), plus ``meta.extraction_pipeline`` recording provenance (found_by /
    corroboration / quote_state / verified_by — WP-B2). ``rejected`` counts
    unanchored ensemble items (the SEC-3 quote gate runs before any policy) plus
    representatives that the judge found unsupported, not those it gave no verdict on.
    Idempotent like v1: same window re-run dedupes on (kind, uri, content_hash).
    """
    from kbworker import sessions

    rejected = report["unanchored"] + report["rejected_reps"]
    saved = sessions._mint_entries(
        [
            {
                "item": surv["item"],
                "repair": surv["repair"],
                "meta_seed": {
                    "extractor": surv["model"],
                    "extraction_pipeline": surv["extraction_pipeline"],
                },
            }
            for surv in report["survivors"]
        ],
        project=report["project"],
        uri=report["uri"],
        text=text,
        code_ref=report.get("code_ref"),
        branch=report.get("branch"),
        extra_meta=extra_meta,
        base_detail={"rejected_count": rejected, **(report.get("extra_detail") or {})},
        gate_rejections=list(report.get("gate_rejections") or []),
    )
    return saved, rejected
