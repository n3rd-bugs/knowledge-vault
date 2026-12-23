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
    if silent := _transcripts_line(counts):
        lines.append(silent)
    if lost := eval_lost_reason(counts):
        lines.append(f"ALERT: {eval_lost_words(counts)} ({lost})")
    return lines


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
        "Claude Code's transcripts changed? (kbworker.session_records)"
    )


def eval_lost_words(meta: Mapping[str, Any]) -> str:
    """What went wrong with a search test that has a lost reason. Its numbers are there when
    only the comparison after them failed (earlier nights, floors): then the test did run."""
    if meta.get("eval_hit_at_5") is not None:
        return "search test ran, but its check failed"
    return "search test did not run"


def eval_lost_reason(meta: Mapping[str, Any]) -> str | None:
    """Why a run's search test is missing, or None when nothing is wrong.

    For an error only the exception's class: its text may quote a private test question. A
    missing test file counts only on a server that had one lately (``eval_replay_missing``,
    kbworker.eval_sentinel), so a server without a test stays silent.
    """
    status = meta.get("eval_status")
    if status == "error":
        return str(meta.get("eval_replay_error") or "unknown error")
    if status == "skipped" and meta.get("eval_replay_missing"):
        return "no test file"
    return None
