"""kbworker.drainstats — the drain's shared per-run telemetry dict + its seeding.

Split from :mod:`kbworker.cohort` (mechanical move, 2026-08-14): the deferral-cap
telemetry pushed that file past the 300-line ratchet, and the stats dict is its
own concern. ``cohort`` re-imports every name, which is the established seam
``consolidate`` and ``prep`` already use — the dict stays ONE object, mutated in
place on every side and never rebound. Same logger name as the drain on purpose:
journald grep recipes depend on it.
"""

from __future__ import annotations

import logging
from typing import Any

from kbcore import ingest_queue, llm, llm_items
from kbcore.config import settings
from kbcore.session_records import FEW_WORDS, FEW_WORDS_FROM, SILENT_MAX_CHARS
from kbworker import ensemble

logger = logging.getLogger("kbworker.consolidate")

# Cohort telemetry for the run report. The FIRST attempt at cohorting shipped
# with only a logger.info, and when throughput did not improve there was no way
# to answer "did it even run?" without grepping journald — the same blind spot
# that let 40% of embeddings run on CPU unnoticed. An optimisation you cannot
# observe is an optimisation you cannot trust.
_COHORT_STATS: dict[str, Any] = {}


def reset_cohort_stats(cohort_size: int) -> None:
    """Zero the per-run cohort telemetry (start of a drain).

    Keys are ADDED, never renamed: the report is persisted in
    ``consolidation_requests.result`` and compared night over night.
    """
    _COHORT_STATS.clear()
    _COHORT_STATS.update(
        {
            "cohort_size": cohort_size,
            "cohort_batches": 0,
            "cohort_jobs": 0,
            "cohort_jobs_read": 0,  # ADDED 2026-12-23: of these, read by at least one model
            "cohort_primary_answered": False,  # ADDED 2026-12-23: the primary, last seen
            "cohort_failures": 0,
            "cohort_plans": 0,
            "cohort_plan_failures": 0,
            "cohort_judge_batches": 0,
            "cohort_judge_failures": 0,
            "cohort_eligible": 0,
            "cohort_mode": ensemble.mode(),
            # Refill telemetry (added, never renamed): how many times the drain
            # went back for more, and how many groups it took up in total. A run
            # that did one refill on a deep queue is the old rows-vs-jobs bug
            # coming back, and there would otherwise be no way to see it.
            "cohort_refills": 0,
            "cohort_groups_considered": 0,
            # ADDED 2026-11-02 (KB 57972): groups taken only because their oldest row
            # waited out queue_groups.COALESCE_MAX_WAIT_HOURS (an always-on session).
            "cohort_groups_overdue": 0,
            # Per-window checkpoint telemetry (ADDED 2026-08-10, never renamed): windows
            # a resumed group skipped, groups resumed, failed writes (swallowed in cohort).
            "cohort_windows_resumed": 0,
            "cohort_groups_resumed": 0,
            "cohort_checkpoint_failures": 0,
            # Windows left unread because a model did not answer (ADDED 2026-12-23). Never a
            # content failure: those stay report-only (below).
            "cohort_windows_deferred": 0,
            # ADDED 2026-12-30: windows that were left out because they cannot be read, and
            # windows that only the other models could read (ensemble.only_others_read). The
            # sessions of the first are the content_failures below.
            "cohort_windows_unreadable": 0,
            "cohort_jobs_without_primary": 0,
            "cohort_primary_broken": False,
            # Deferral-cap visibility (ADDED 2026-08-14, review #3 P1 rider):
            # rows mark_deferred ESCALATED to terminal 'failed' this run, and the
            # end-of-drain count of groups sitting near the cap. An escalation
            # used to be journald-only (retention <36h) — silent by the time an
            # owner looked.
            "deferral_escalations": 0,
            "groups_near_deferral_cap": 0,
            # Content-failure visibility (ADDED 2026-08-16, review #4 P0 rider):
            # groups that failed CONTENT-deterministically this run, and groups
            # every row of which hit the attempts cap doing so. The terminal
            # retirement gets the digest line KB 19666's watchlist promised;
            # sub-cap content failures stay report-only (they retry tomorrow).
            "content_failures": 0,
            "attempts_cap_retirements": 0,
            # ADDED 2026-11-02 (KB 57972): rows of a group that is still retrying (an
            # always-on session's rows carry different attempt counts) retired at the cap.
            "attempts_cap_rows_retired": 0,
            # Which groups those two counts mean (ADDED 2026-12-24). Nested, like extract_shape.
            "attempts_cap_names": {},
            # Malformed-JSON recovery (ADDED 2026-09-12): extractor replies that
            # parsed only after the seed+1 re-ask, that were salvaged item by
            # item, and that stayed unparseable (kbcore.llm_json.recover_items).
            "extract_json_retry_ok": 0,
            "extract_json_salvaged": 0,
            "extract_json_failed": 0,
            # Items and replies lost to a shape nobody can read (ADDED 2026-12-23,
            # kbcore.llm_items). Nested: the report's body is search text.
            "extract_shape": {},
        }
    )
    for counters in (llm.JSON_COUNTERS, llm_items.COUNTS):
        counters.update(dict.fromkeys(counters, 0))


def note_transcript(
    raw_chars: int,
    text_chars: int,
    rows: int,
    whole_chars: int | None = None,
    *,
    copied_chars: int = 0,
    chars_with_words: int | None = None,
) -> None:
    """Add one piece of a session to ``transcripts``: how much of the night's transcripts was
    words, and how much came in pieces with next to none (``silent_chars``; the push warns of
    it, :mod:`kbworker.digest_health_lines`). ``unread_rows`` left the queue without a model.
    ``copied_chars``, which a fork took over from its original (:mod:`kbcore.session_copies`),
    are in none of the other figures.

    ``whole_chars`` counts the words before the program's own sentences were left out. A piece
    that held only those is not silent: they were found where they always stand.
    ``chars_with_words`` is the part of the piece in which words can stand
    (:func:`kbcore.session_records.chars_with_words`), and only that is held against them.

    ONE nested value on purpose: a plain number would become a line in the body of the
    report, and that body is searched (kbcore.report_meta).
    """
    said = text_chars if whole_chars is None else whole_chars
    seen = _COHORT_STATS.setdefault(
        "transcripts", {"raw_chars": 0, "text_chars": 0, "silent_chars": 0, "unread_rows": 0}
    )
    seen["raw_chars"] += raw_chars
    seen["text_chars"] += text_chars
    if copied_chars:
        seen["copied_chars"] = seen.get("copied_chars", 0) + copied_chars
    size = raw_chars if chars_with_words is None else chars_with_words
    if said < size * FEW_WORDS and (not said or size > FEW_WORDS_FROM):
        seen["silent_chars"] += size
    if not text_chars and (said or size <= SILENT_MAX_CHARS):
        seen["unread_rows"] += rows


def note_yield(saved: int, known: int) -> None:
    """Count a window in ``read_again`` when most of its notes were there before it was read.

    The same text gives the same notes, so many such windows are a session that was read a
    second time. Nothing else shows it: on 2026-12-24 a lost checkpoint cost 150 windows and
    six hours for 7 new notes, in a log without one error. Nested like ``transcripts``.
    """
    if known > saved:
        again = _COHORT_STATS.setdefault("read_again", {"windows": 0, "notes": 0})
        again["windows"] += 1
        again["notes"] += known


#: What is left of a session, night after night, are the windows that no model can read. They
#: are often alone in the first cohort of a run, before any model has proved to be alive.
LEFT_OVER = 3


def note_prefetch(replies: list[dict[str, Any]]) -> bool:
    """Count what one cohort's models read, and say whether the primary extractor is alive.

    One window alone cannot prove that it is not: then what the run last saw counts, or a
    text that the model cannot read would pass for an outage. Several windows without its
    reply are one. An answer that nobody can use proves it alive as well, but only for a few
    windows (:data:`LEFT_OVER`): when it has nothing better for a whole cohort, the model is
    broken, and the texts wait, also those of a small cohort, until it reads one again.
    ``cohort_jobs_read`` counts the windows that at least one model read: what a window costs
    is counted over these.
    """
    primary = settings.kb_extract_model
    here = any(primary in reply for reply in replies)
    if here:
        _COHORT_STATS["cohort_primary_broken"] = False
    elif any(primary in getattr(reply, "unusable", ()) for reply in replies):
        if len(replies) > LEFT_OVER:
            _COHORT_STATS["cohort_primary_broken"] = True
        here = not _COHORT_STATS.get("cohort_primary_broken")
    if here or len(replies) > 1:
        _COHORT_STATS["cohort_primary_answered"] = here
    read = sum(1 for reply in replies if reply)
    _COHORT_STATS["cohort_jobs_read"] = _COHORT_STATS.get("cohort_jobs_read", 0) + read
    return here or bool(_COHORT_STATS.get("cohort_primary_answered"))


def record_deferral_pressure() -> None:
    """End-of-drain: count groups near the deferral cap into the run report.

    AFTER the drain on purpose, so tonight's deferral bumps are included: a group
    arriving at DEFERRAL_CAP-2 tonight is ~2 nights from a terminal escalation
    the owner would otherwise first learn about from a queue that had quietly
    stopped retrying. Swallow-and-count like every piece of bookkeeping here —
    telemetry must never fail the drain it reports on.
    """
    for key, n in llm.JSON_COUNTERS.items():
        _COHORT_STATS[f"extract_json_{key}"] = n
    _COHORT_STATS["extract_shape"] = dict(llm_items.COUNTS)
    try:
        _COHORT_STATS["groups_near_deferral_cap"] = ingest_queue.near_deferral_cap_groups()
    except Exception:  # noqa: BLE001 — never let bookkeeping fail the drain
        logger.warning("near-deferral-cap count failed", exc_info=True)
