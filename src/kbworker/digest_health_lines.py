"""kbworker.digest_health_lines — what the push says about a night that broke.

A step that crashed, a model that did not answer and a search test that did not run all
leave zeros behind, and a zero reads like a quiet night. Each gets one ``ALERT:`` line here,
and any of them makes the push a high-priority ``KB ALERT`` (:func:`kbworker.digest.
push_run_digest`). Rendering only, pure ASCII, and no line without its cause in the counts.
A module of its own because digest.py and digest_lines.py have no room left.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from kbcore.config import settings
from kbcore.triage_rest import MODEL_UNAVAILABLE

#: The counts a step fills besides its own key: its crash makes these false zeros too.
_ALSO_FILLED = {
    "queued_drained": ("queued_items_saved",),
    "contradictions_queued": ("contradiction_pairs_judged",),
}
_TRIAGE_STEPS = ("review_triaged", "review_triaged_topup")


def _failed(counts: Mapping[str, Any]) -> list[str]:
    failed = counts.get("steps_failed")
    return [str(key) for key in failed] if isinstance(failed, list) else []


def drop_failed_counts(counts: Mapping[str, Any]) -> Mapping[str, Any]:
    """``counts`` without the seeded zeros of the steps that failed.

    The report keeps them; only the push must not print "triaged: 0" for a crash. What a step
    counted before it failed (pairs judged, rows the top-up triaged) is a true number and stays.
    """
    failed = _failed(counts)
    if not failed:
        return counts
    hidden = {key for step in failed for key in (step, *_ALSO_FILLED.get(step, ()))}
    return {k: v for k, v in counts.items() if v or k not in hidden}


def health_alert_lines(counts: Mapping[str, Any]) -> list[str]:
    """The alert lines of a broken night; empty on every other one."""
    lines: list[str] = []
    if failed := _failed(counts):
        names = ", ".join(dict.fromkeys(failed))
        lines.append(f"ALERT: failed step(s): {names} (journalctl --user -u kb-consolidate)")
    if outage := _models_line(counts):
        lines.append(outage)
    if counts.get("report_embedding_deferred"):
        lines.append("ALERT: embedder did not answer, report saved without vectors")
    if left_out := counts.get("models_left_out"):
        names = ", ".join(left_out)
        lines.append(f"ALERT: no answer from {names} (the queue was read with the other models)")
    if silent := _transcripts_line(counts):
        lines.append(silent)
    if stuck := _main_model_line(counts):
        lines.append(stuck)
    if again := _read_again_line(counts):
        lines.append(again)
    if lost := eval_lost_reason(counts):
        lines.append(f"ALERT: {eval_lost_words(counts)} ({lost})")
    if below := _below_floor_line(counts):
        lines.append(below)
    return lines


def disk_lines(counts: Mapping[str, Any]) -> list[str]:
    """One alert line when a disk is as full as ``KB_DISK_ALERT_PCT``. It comes back every
    morning, so it does not raise the push to a KB ALERT: a disk fills over weeks."""
    backups = counts.get("backups_disk")
    used = {
        "disk": counts.get("disk_pct"),
        "backups disk": backups.get("pct") if isinstance(backups, Mapping) else None,
    }
    limit = settings.kb_disk_alert_pct
    full = [
        f"{name} {pct:.0f}% full"
        for name, pct in used.items()
        if isinstance(pct, int | float) and not isinstance(pct, bool) and 0 < limit <= pct
    ]
    return [f"ALERT: {', '.join(full)} - free space before writes fail"] if full else []


#: A note that takes more than one line in twenty, over all sessions, hardly answers them all.
#: With fewer lines a week a good one gets there by chance.
_RECALL_SHARE = 0.05
_RECALL_MIN_LINES = 200


def recall_lines(counts: Mapping[str, Any]) -> list[str]:
    """One line when a single note takes a large share of what sessions are shown unasked
    (:mod:`kbcore.recall_count`). A hint to look at that note, so it does not raise the push.
    Its number only: a title is stored text, and it would stand on a locked phone."""
    top = counts.get("recall_top")
    if not isinstance(top, Mapping):
        return []
    lines, total = top.get("lines") or 0, top.get("total") or 0
    if not all(isinstance(n, int | float) for n in (lines, total)):
        return []
    if total < _RECALL_MIN_LINES or lines <= total * _RECALL_SHARE:
        return []
    note, share = top.get("id"), f"{lines / total:.0%} of {total} lines in 7 days"
    return [f"RECALL: note {note} took {share} (kb get {note})"]


def _below_floor_line(counts: Mapping[str, Any]) -> str | None:
    """The search test ended below a floor while the reranker left questions unanswered. Such a
    night opens no review row and is nobody's baseline (:mod:`kbworker.eval_regression`), but the
    searches of the day have the same trouble."""
    found = counts.get("eval_regression_measurement")
    if not isinstance(found, Mapping) or not found.get("below_floor"):
        return None
    floors = counts.get("eval_floor_hit_at_5"), counts.get("eval_floor_mrr")
    return (
        f"ALERT: search test below its floor: hit@5 {found.get('hit_at_5')} (floor {floors[0]}), "
        f"MRR {found.get('mrr')} (floor {floors[1]}); "
        f"no reranker for {found.get('rerank_fallback')} question(s)"
    )


def _models_line(counts: Mapping[str, Any]) -> str | None:
    """``ALERT: a model did not answer: N window(s) not read, triage stopped`` or None. The
    model may be gone or only slow once: a judge's timeout puts off its whole session."""
    parts: list[str] = []
    if windows := counts.get("cohort_windows_deferred"):
        parts.append(f"{windows} window(s) not read")
    stopped = counts.get("stopped")
    stops = [stopped.get(step) for step in _TRIAGE_STEPS] if isinstance(stopped, Mapping) else []
    if any(isinstance(s, Mapping) and s.get("reason") == MODEL_UNAVAILABLE for s in stops):
        parts.append("triage stopped")
    return f"ALERT: a model did not answer: {', '.join(parts)}" if parts else None


#: A night brings a few KB of pieces without words (35 KB in three weeks). Much more means that
#: the reader no longer finds the words of some machine: the format is Claude Code's own and can
#: change with any update. Pieces are counted, not the night: one ordinary session would hide it.
_SILENT_NIGHT_CHARS = 200_000


def _transcripts_line(counts: Mapping[str, Any]) -> str | None:
    """``ALERT: almost no words in 2.7 MB of sessions: ...`` or None."""
    seen = counts.get("transcripts")
    silent = seen.get("silent_chars") if isinstance(seen, Mapping) else None
    if not silent or silent < _SILENT_NIGHT_CHARS:
        return None
    return (
        f"ALERT: almost no words in {silent / 1e6:.1f} MB of sessions: has the format of "
        "Claude Code's transcripts changed? (kbcore.session_records)"
    )


#: The model falls into a loop on one window in a few hundred. Ten in a night are another matter.
_WITHOUT_MAIN_MODEL = 10


def _main_model_line(counts: Mapping[str, Any]) -> str | None:
    """``ALERT: gemma4:12b could not read 12 windows, only the other models did`` or None. In a
    small night it is enough that the model read none of them."""
    windows = counts.get("cohort_jobs_without_primary") or 0
    all_of_them = windows > 1 and windows == counts.get("cohort_jobs_read")
    if windows < _WITHOUT_MAIN_MODEL and not all_of_them:
        return None
    model = settings.kb_extract_model
    return f"ALERT: {model} could not read {windows} windows, only the other models did"


#: A few such windows are chance (a short session that came twice). Ten are about half an hour
#: of reading that the checkpoint of a half-read session should have saved.
_READ_AGAIN_WINDOWS = 10


def _read_again_line(counts: Mapping[str, Any]) -> str | None:
    """``ALERT: 150 windows gave hardly a note that was not there before: ...`` or None."""
    again = counts.get("read_again")
    windows = again.get("windows") if isinstance(again, Mapping) else None
    if not windows or windows < _READ_AGAIN_WINDOWS:
        return None
    return (
        f"ALERT: {windows} windows gave hardly a note that was not there before: was a "
        "session read twice? (kbcore.queue_checkpoint)"
    )


def eval_lost_words(meta: Mapping[str, Any]) -> str:
    """What went wrong with a search test that has a lost reason. Its numbers are there when
    only the comparison after them failed (earlier nights, floors): then the test did run."""
    if meta.get("eval_hit_at_5") is not None:
        return "search test ran, but its check failed"
    return "search test did not run"


def eval_lost_reason(meta: Mapping[str, Any]) -> str | None:
    """Why a run's search test is missing, or None when nothing is wrong.

    An error is told as far as it is safe to show (``kbcore.eval_golden.shown_error``). A
    missing test file counts only on a server that had one lately (``eval_replay_missing``,
    kbworker.eval_sentinel), so a server without a test stays silent.
    """
    status = meta.get("eval_status")
    if status == "error":
        return str(meta.get("eval_replay_error") or "unknown error")
    if status == "skipped" and meta.get("eval_replay_missing"):
        return "no test file"
    return None
