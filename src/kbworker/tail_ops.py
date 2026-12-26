"""kbworker.tail_ops — the LLM-tail consolidation steps and the stand-down log.

Split from ``kbworker.consolidate`` (mechanical extraction, 2026-08-04). These
are the per-project tail steps (dedupe, summaries, contradictions, doc-refresh)
plus the shared stop bookkeeping (``_STOP_LOG`` / ``_note_stop``) they and the
drain both write to. ``consolidate`` re-exports every name here so existing call
sites, tests, and ``tail_steps``'s lazy ``consolidate._note_stop`` wrapper keep
working; the dicts are shared BY REFERENCE and mutated in place, never rebound.

The evidence step and its patched cap (``EVIDENCE_PAIR_CAP``) stay in
``consolidate`` — tests monkeypatch the cap on that module and the read must
keep resolving there. Same logger name as the parent on purpose.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime

from kbcore import consolidation, llm, review_judge_gate
from kbcore.config import settings
from kbcore.doc_revisions import same_uri_active_pairs
from kbcore.errors import AlreadySuperseded, KBError
from kbcore.review import close_contradiction_rows_for
from kbcore.supersede import supersede
from kbworker import (
    contradiction_blanks,
    contradiction_walk,
    prep,
    summary_budget,
    summary_stamps,
)
from kbworker.contradiction_budget import _contradiction_pair_cap, no_verdict_guard

logger = logging.getLogger("kbworker.consolidate")

CONTRA_LOW, CONTRA_HIGH = 0.80, 0.95

# Contradiction pairs judged this run, across projects — the budget is shared
# (settings.kb_contradiction_pair_cap) and PER RUN, not per night (a resumed fragment
# gets a fresh allotment; day-keyed caps are Wave I), so it has to be counted somewhere
# both _contradictions and the report can see. Reset per run, like _COHORT_STATS.
_CONTRA_STATS: dict[str, int] = dict.fromkeys(
    ("judged", "no_verdict", "resting", "fresh_judged", "fresh_blank"), 0
)
_CONTRA_BLANK: list[list[int]] = []  # [a_id, b_id] of each no-verdict pair this run (KB 55589)
_SUMMARY_STATS: dict[str, int] = {"summaries_capped": 0, "summary_sources_left_out": 0}

# "lock lost" / "deadline" / "battery" / None — see ``consolidate.should_stop``.
StopCheck = Callable[[], "str | None"]

# So many topics in a row without a summary mean that the model is gone, not that they are hard.
SUMMARY_FAILURES_MAX = 3

# How often a per-item loop asks ``consolidate.should_stop``. The answer is
# cached (_STOP_CACHE_SECONDS) so the cost is a modulo, not a SQLite read; the
# bound that matters is the OVERSHOOT — at most this many more LLM calls after
# the grid drops or the deadline passes.
STOP_CHECK_EVERY = 5


# Why each step stood down, and how much it left behind. Persisted in the run
# report (counts["stopped"]) — a run that quietly did a third of its work is
# indistinguishable from a broken one unless it SAYS why it stopped. The object
# lives in kbworker.stop_log (review #9a: it also carries the run's start and
# first battery stand-down instants) and is re-imported here, so
# ``tail_ops._STOP_LOG`` / ``consolidate._STOP_LOG`` stay ONE shared object.
from kbworker.stop_log import _STOP_LOG, pause_payload  # noqa: E402, F401


def _note_stop(step: str, reason: str, deferred: int) -> None:
    """Record + log that ``step`` stood down, and how much it deferred.

    The wording is deliberate (review #6): the old "nothing is lost" was FALSE
    for the summaries step while its need was judged against a run mark that
    ``_write_report`` advanced unconditionally — a stood-down step's unreached
    tags were silently dropped. Every step's remaining work is now re-derived
    from the queue/data on the next eligible run, and the log claims exactly
    that, no more.

    THE NUMBER IS THE STEP'S HONEST REMAINING WORK, in the step's own unit
    (review #8): for the drain, still-pending queue ROWS that already existed at
    run start (H6 — a submission landing mid-run is not 'deferred'); for
    summaries, tags this run would actually have WRITTEN (H8 — the all-flagged
    residue and stamped no-yield tags are excluded); for contradictions and
    evidence, candidate pairs. Callers pass exactly what the next eligible run
    will find waiting, so the pause marker, the report and the digest agree.
    """
    prior = _STOP_LOG.get(step, {}).get("deferred", 0)
    _STOP_LOG[step] = {"reason": reason, "deferred": prior + deferred}
    _STOP_LOG.note_reason(reason)  # stamps the FIRST battery stand-down of the run (#9a INS-2)
    logger.warning(
        "step %r pausing (%s): %d unit(s) of remaining work deferred — the next "
        "eligible run re-derives its remaining work and resumes here",
        step,
        reason,
        deferred,
    )


def _summaries(since: datetime | None, stop: StopCheck | None = None) -> int:
    """Step 2: (re)write the topic summaries that matter (:mod:`kbcore.summary_need`).

    ``stop`` is the run's stand-down guard (``consolidate.should_stop``), asked
    every :data:`STOP_CHECK_EVERY` tags because each tag is a summarizer call.
    Tags not reached are simply re-selected next run — LOSSLESSLY, since review
    #6: need is derived per tag from the DATA (what changed since the tag's own
    newest summary, :func:`kbcore.summary_need.tags_needing_summary`), not from
    the run mark ``_write_report`` used to advance even over a stood-down step.
    ``since`` rides along for the call/patch surface only.

    TODO == WRITABLE WORK (review #8 H8). The selection applies the same content
    exclusion the feeding query does (H8a, in SQL), and a tag a prior attempt
    could not summarize — too few sources, or an EMPTY body from the model — is
    stamped (:mod:`kbworker.summary_stamps`) and skipped until new items arrive
    for it (H8b). So the 'deferred' number a stand-down reports is tags this run
    would actually have written, never a residue re-tried nightly, and a no-yield
    tag costs exactly one summarizer call per change in its feeding set.

    BUDGET (KB 55031): the sources are fitted to the prompt ceiling first
    (:mod:`kbworker.summary_budget`, newest first); the summary is written from and
    linked to ONLY the fitted ones, and a cut tag logs one WARNING and counts in
    ``_SUMMARY_STATS`` instead of being silently truncated by Ollama.

    SHARE: an unattended pass stops after ``kb_summary_minutes``. The number of topics grows
    with what was read, and a weekend's worth would push the steps after it, and the report,
    past the next pass. So the topics that somebody read come first, then those with the most
    changes. One that fails
    (the busiest may be too much for the model) does not hold up the others: the step goes
    on, and ends as failed only after :data:`SUMMARY_FAILURES_MAX` in a row, an outage.
    """
    _SUMMARY_STATS.update(summaries_capped=0, summary_sources_left_out=0)
    written = 0
    stamps = summary_stamps.load()
    selected = consolidation.tags_needing_summary(since)
    todo = [t for t in selected if not summary_stamps.skip(stamps, *t)]
    if len(selected) != len(todo):
        logger.info(
            "summaries: %d stamped tag(s) skipped — a prior attempt yielded nothing and "
            "no new item has arrived for them since",
            len(selected) - len(todo),
        )
    share, started = settings.kb_summary_minutes * 60, time.monotonic()
    failed: list[tuple[str, str, int]] = []  # in a row, up to here
    for n, (project, tag, new_count) in enumerate(todo):
        if stop is not None and n % STOP_CHECK_EVERY == 0:
            spent = share > 0 and time.monotonic() - started >= share
            if reason := stop() or ("summary-share" if spent else None):
                _note_stop("summaries_written", reason, len(todo) - n)
                break
        sources = consolidation.active_items_with_tag(project, tag)
        total = len(sources)
        sources, left_out = summary_budget.fit_summary_sources(tag, sources)
        if left_out:
            _SUMMARY_STATS["summaries_capped"] += 1
            _SUMMARY_STATS["summary_sources_left_out"] += left_out
            logger.warning(
                "summaries: project=%s tag=%s kept %d/%d sources; token ceiling=%d",
                project,
                tag,
                len(sources),
                total,
                prep._token_ceiling(),
            )
        if len(sources) < 3:
            if total < 3 and consolidation.retire_summary(project, tag):
                logger.info("summary of %s / %s archived: its notes were turned down", project, tag)
            summary_stamps.record(stamps, project, tag, new_count, "too_few_sources")
            continue
        try:
            body = llm.summarize_items(tag, sources)
        except KBError:
            failed.append((project, tag, new_count))
            if len(failed) >= SUMMARY_FAILURES_MAX or (n == len(todo) - 1 and not written):
                raise
            logger.warning("summary of %s / %s failed; going on", project, tag, exc_info=True)
            continue
        for bad in failed:  # the model answers: it was these topics, so they wait for new items
            summary_stamps.record(stamps, *bad, "error")
        failed.clear()
        if not body.strip():
            summary_stamps.record(stamps, project, tag, new_count, "empty_body")
            continue
        consolidation.create_summary(project, tag, body, [s["id"] for s in sources])
        summary_stamps.clear(stamps, project, tag)
        written += 1
    return written


def _contradictions(project: str, stop: StopCheck | None = None, cap: int | None = None) -> int:
    """Step 3: judge near-but-not-dup pairs; queue confirmed conflicts (never auto-supersede).

    One LLM call per pair, so this is one of the three tail steps that used to
    run past the deadline unbounded: ``stop`` is asked every
    :data:`STOP_CHECK_EVERY` pairs and ``cap`` bounds the pairs judged (the
    caller's REMAINING share of the per-RUN budget). Stopping loses nothing — a
    pair that is still near-but-not-dup is re-offered by the same query next run,
    and ``record_contradiction`` is idempotent for the ones already judged.

    Every verdict — overwhelmingly "no contradiction" — is remembered in
    ``contradiction_judgements`` so the next night does not re-pay for it
    (:func:`kbcore.consolidation.record_pair_judgement`; ~90% of this step's cost
    was re-judged negatives), AFTER the contradiction is queued: a kill between the
    two loses the memory, not the finding. A reply with NO verdict (None: empty,
    unparseable, even after :func:`kbcore.llm.items_contradict`'s one re-ask) is not a
    "no" — counted, warned, never remembered (KB 55589); the pair rests a week
    (:mod:`kbworker.contradiction_blanks`) instead of taking the head of every night,
    and a seat that stops answering altogether stands the step down
    (:func:`kbworker.contradiction_budget.no_verdict_guard`, wired in
    :func:`_contradictions_all`).
    """
    queued = 0
    blanks = contradiction_blanks.load()  # pairs that gave no verdict lately rest (KB 55589)
    more = None if cap is None else cap + len(blanks)
    pairs = consolidation.contradiction_pairs(project, CONTRA_LOW, CONTRA_HIGH, limit=more)
    pairs, resting = contradiction_blanks.select(blanks, pairs, cap)
    if resting:
        _CONTRA_STATS["resting"] += resting
        logger.info("contradictions: %d no-verdict pair(s) in %s resting", resting, project)
    for n, (a_id, b_id, _sim) in enumerate(pairs):
        if stop is not None and n % STOP_CHECK_EVERY == 0 and (reason := stop()):
            _note_stop("contradictions_queued", reason, len(pairs) - n)
            break
        (a_title, a_body), (b_title, b_body) = consolidation.item_pair_texts(a_id, b_id)
        verdict = llm.items_contradict(a_title, a_body, b_title, b_body)
        _CONTRA_STATS["judged"] += 1
        fresh = not contradiction_blanks.known(blanks, a_id, b_id)  # a retry never trips it
        _CONTRA_STATS["fresh_judged"] += fresh
        if verdict is None:  # fitted + re-asked, so rare; it rests, then is asked again
            _CONTRA_STATS["no_verdict"] += 1
            _CONTRA_STATS["fresh_blank"] += fresh
            _CONTRA_BLANK.append([a_id, b_id])
            contradiction_blanks.record(blanks, a_id, b_id)
            logger.warning("contradiction judge gave no verdict on pair %s/%s", a_id, b_id)
            continue
        contradiction_blanks.clear(blanks, a_id, b_id)
        if verdict and consolidation.record_contradiction(a_id, b_id):
            queued += 1
            try:  # provenance (which judge queued it); bookkeeping, never a gate
                review_judge_gate.stamp_judged_by(a_id, b_id)
            except Exception:  # noqa: BLE001
                logger.warning("stamping the judge on pair %s/%s failed", a_id, b_id)
        try:
            consolidation.record_pair_judgement(a_id, b_id, verdict)
        except Exception:  # noqa: BLE001 — the memory is an optimisation, never a gate
            # Same rule as the cohort path: an optimisation that can fail the step is
            # not one; a pair whose memory did not land is simply judged again next run.
            logger.warning("recording the judgement for pair %s/%s failed", a_id, b_id)
    return queued


def _contradictions_all(
    projects: list[str], stop: StopCheck | None = None, cap: int | None = None
) -> int:
    """Step 3 across every project under ONE shared per-RUN pair budget.

    The budget is per RUN (a resumed fragment gets a fresh allotment; day-keyed
    caps are Wave I), not per project, so a single large project cannot
    consume the whole GPU window; each run starts with the project after the last
    one the previous run reached (:mod:`kbworker.contradiction_walk`), so what is
    not reached comes first next time (nothing is lost).
    ``stop`` is asked before each project's scan for candidates, so that a run past its
    deadline starts none.
    The default budget is day-aware (:func:`_contradiction_pair_cap`); an
    explicit ``cap`` overrides it, and ``cap`` of 0 is the kill switch — no pair
    is judged at all.
    """
    _CONTRA_STATS.update(dict.fromkeys(_CONTRA_STATS, 0))
    _CONTRA_BLANK.clear()
    budget = _contradiction_pair_cap() if cap is None else int(cap)
    stop = no_verdict_guard(stop, _CONTRA_STATS)  # a seat that cannot answer stands down
    queued = 0
    projects = contradiction_walk.from_next(projects)
    for index, project in enumerate(projects):
        remaining = budget - _CONTRA_STATS["judged"]
        if remaining <= 0:
            logger.info("contradiction judging hit the per-run cap of %d pairs", budget)
            break
        if reason := stop():
            _note_stop("contradiction_projects_deferred", reason, len(projects) - index)
            logger.warning("contradiction projects deferred to the next run: %s", projects[index:])
            break
        contradiction_walk.reached(project)
        queued += _contradictions(project, stop, remaining)
    return queued


def _doc_refresh(projects: list[str]) -> int:
    """Step 0b: retire stale doc revisions + close their moot contradiction rows.

    Backlog counterpart of the scan-time hook (supersede_doc_refresh): any
    same-uri active pairs that predate the hook get resolved here — BEFORE
    dedupe (which would mislabel a revision pair 'duplicate') and before the
    contradiction scan wastes LLM calls on them. Per-pair isolation.
    """
    resolved = attempted = failed = 0
    for project in projects:
        for stale, newest in same_uri_active_pairs(project):
            attempted += 1
            try:
                supersede(stale, new_item_id=newest, reason="auto: newer revision of same document")
                close_contradiction_rows_for(stale, newest)
                resolved += 1
            except AlreadySuperseded:
                continue
            except Exception:  # noqa: BLE001 — one bad pair must not abort the sweep
                failed += 1
                logger.exception("doc-refresh sweep failed for %s -> %s", stale, newest)
    if attempted and failed == attempted:
        raise RuntimeError("document refresh failed for every pair")
    return resolved
