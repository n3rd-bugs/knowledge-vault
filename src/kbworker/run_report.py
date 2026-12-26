"""kbworker.run_report — host telemetry, the timed step runner and the run report.

Split from :mod:`kbworker.consolidate` (mechanical move, 2026-09-03, review #8
H0) to buy that file room under its size ratchet; nothing here changed.
``consolidate`` re-imports every name (main() and the tests call them as
``consolidate.<name>``), and the logger keeps the ``kbworker.consolidate`` name
because ``_run_step``'s ">= 60 s" WARNING is a journald recipe.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kbcore import (
    evidence,
    extraction_stats,
    judge_fit,
    llm_caps,
    llm_meter,
    llm_silence,
    queue_flow,
    report_meta,
    triage_rest,
)
from kbcore.config import settings
from kbcore.db import check_lock, lock_retaken
from kbcore.errors import EmbedderUnavailable
from kbcore.ingest import ingest
from kbworker import backlog, digest, ensemble_yield
from kbworker.digest_backup_lines import backup_alert_lines
from kbworker.digest_drive_lines import drive_alert_lines
from kbworker.digest_health_lines import disk_lines, health_alert_lines
from kbworker.digest_lines import _eval_red_line, battery_paused
from kbworker.digest_resend_alert import resend_alert_lines

logger = logging.getLogger("kbworker.consolidate")


def _disk_pct(p: Path) -> float:
    """Percent used on the filesystem holding ``p``."""
    usage = shutil.disk_usage(p)
    return round(usage.used / usage.total * 100, 1)


def _disk_use() -> dict[str, Any]:
    """``disk_pct`` of the filesystem holding KB_RAW, and ``backups_disk`` where KB_BACKUPS is
    on another one: nested, so meta only (the body is search vocabulary, kbcore.report_meta)."""

    def there(p: Path) -> Path:
        while not p.exists() and p != p.parent:
            p = p.parent
        return p if p.exists() else Path("/")

    raw = there(settings.raw)
    use: dict[str, Any] = {"disk_pct": _disk_pct(raw)}
    try:
        backups = there(settings.backups)
        if backups.stat().st_dev != raw.stat().st_dev:
            use["backups_disk"] = {"pct": _disk_pct(backups)}
    except OSError:  # a backup disk that went away must not cost the report
        logger.warning("disk use of KB_BACKUPS unavailable", exc_info=True)
    return use


def _host_memory(meminfo: Path = Path("/proc/meminfo")) -> tuple[float, float]:
    """(swap % used, MemAvailable in GiB) — ONE procfs read, beside disk_pct.

    Swap hit 14G/16G on 2026-08-21 with zero telemetry anywhere (review #5
    ops-3). Framing per the verifier: cold-page parking under the consolidate
    cgroup plus Ollama loads, NOT imminent OOM — 43Gi MemAvailable at the peak —
    so this is telemetry, never an alarm. The digest renders a positive-only
    line when swap tops 80% (pkg-reporting); both raw numbers ride every run
    report so the trend is answerable from data. ``meminfo`` is a parameter for
    hermetic tests only.
    """
    fields: dict[str, int] = {}
    for line in meminfo.read_text(encoding="ascii", errors="replace").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            fields[key] = int(parts[0])  # kB
    swap_total = fields.get("SwapTotal", 0)
    swap_pct = (
        round((swap_total - fields.get("SwapFree", 0)) / swap_total * 100, 1) if swap_total else 0.0
    )
    return swap_pct, round(fields.get("MemAvailable", 0) / 1048576, 1)


def _rejection_rate() -> float | None:
    """Share of the extracted notes of the last seven days that were refused."""
    rejected, saved = extraction_stats.extraction_stats()
    total = rejected + saved
    return round(rejected / total, 3) if total else None


def _rerank_probe_step(counts: dict[str, Any]) -> None:
    """Tail step (review #5 ops-4): ask the rerank sidecar to prove it can score.

    ``kbcore.rerank.probe`` (pkg-search) POSTs a fixed two-document probe and
    returns ``{'ok': bool, 'latency_ms': int|None}``, itself fail-open. Guarded
    with ``hasattr`` + try/except so this tree imports and runs even before that
    helper lands: no probe, or no ``kb_rerank_url`` configured, means no keys and
    therefore no digest line (positive-only). A red eval night's meta must say
    which ranking system was measured — on 08-18 nothing ruled the sidecar in or
    out, and it demonstrably parks ~272MB in swap, so first-touch timeouts are
    armed; ``'failed'`` here is the attribution, in meta instead of journald.
    """
    from kbcore import rerank

    if not (settings.kb_rerank_url or "").strip() or not hasattr(rerank, "probe"):
        return
    try:
        result = rerank.probe() or {}
        counts["rerank_probe"] = "ok" if result.get("ok") else "failed"
        counts["rerank_probe_ms"] = result.get("latency_ms")
    except Exception:  # noqa: BLE001 — fail-open like every tail step
        logger.exception("rerank probe failed")
        counts["rerank_probe"] = "failed"
        counts["rerank_probe_ms"] = None


def reset_run_stats() -> None:
    """Zero the per-run LLM telemetry in place, at the start of a run (consolidate.main):
    the judge fitter's trims (judge_fit.FIT_STATS), the length cuts (llm_caps, KB 68363), the
    triage rest counts and breaker (triage_rest, KB 68379) and the evidence no-verdicts
    (evidence, KB 68380). kb-worker is long-lived — its deep-search jobs and a run that died
    before its report leave counts (or a tripped breaker) behind, and a report must carry
    only its own run's."""
    ensemble_yield.reset()
    judge_fit.FIT_STATS.update(dict.fromkeys(judge_fit.FIT_STATS, 0))
    llm_caps.take_counts()
    llm_silence.reset()
    triage_rest.take_counts()
    evidence.take_counts()
    llm_meter.take()  # the model time (PLAN.md §7.3): this run's only


def _run_step(counts: dict[str, Any], key: str, fn) -> None:
    """Run one step, isolating failure: log it, name the step in ``steps_failed`` and leave
    the count at 0. The list is what tells a crash from a step that had nothing to do.

    Also TIMES it. A pass ran for over an hour producing nothing, and there was
    no way to say which step consumed it without guessing — the same blind spot
    that hid a 40% CPU fallback and an inert cohort path. Durations land in the
    run report (counts["step_secs"]), which is persisted in
    consolidation_requests.result, so "where did the hour go" is answerable from
    data on the next run rather than by instrumenting after the fact.
    """
    check_lock()  # KB 61595: a pass whose lock went to another session stops HERE, uncaught
    if retaken := lock_retaken():  # ...and one that took it back says so in its report
        counts["advisory_lock_retaken"] = retaken
    t0 = time.monotonic()
    outer = llm_meter.set_step(key)  # model time is booked to the step that spent it
    try:
        counts[key] = fn()
    except Exception:  # noqa: BLE001 — one step must not abort the pass
        logger.exception("consolidation step %r failed", key)
        counts.setdefault("steps_failed", []).append(key)
    finally:
        llm_meter.set_step(outer)
        secs = round(time.monotonic() - t0, 1)
        counts.setdefault("step_secs", {})[key] = secs
        # WARNING so it survives the unit's default level: an INFO line here was
        # invisible in journald and cost hours of archaeology.
        if secs >= 60:
            logger.warning("consolidation step %r took %.0fs", key, secs)


#: The step that reads the queue (kbworker.consolidate); its model time per MB read is
#: the cost of the queue, the other steps' time is the cost of the rest of the night.
DRAIN_STEP = "queued_drained"


def _capacity(counts: dict[str, Any]) -> None:
    """The capacity figures (PLAN.md §7.3), into ``counts`` for the report and the digest:
    ``llm_time`` (kbcore.llm_meter, one row per step, kind and model) and ``capacity``
    (kbcore.queue_flow plus the drain's model time per window, per thousand tokens and per
    MB of the windows that landed, and the backlog). Both are nested,
    so meta only. Fail-open: a report without them is still written."""
    work = counts.pop("capacity_work", {})
    if timing := llm_meter.take():
        counts["llm_time"] = timing
    try:
        started = counts.get("run_started_at")
        flow = queue_flow.queue_flow(
            datetime.fromisoformat(started) if started else datetime.now(UTC)
        )
    except Exception:  # noqa: BLE001 — telemetry must not cost the report
        logger.exception("capacity figures failed")
        return
    flow |= llm_meter.figures(timing, DRAIN_STEP)
    # Not cohort_jobs: windows that no model answered cost nothing, and an outage would make
    # a window, and with it the backlog, look cheap.
    read = counts.get("cohort_jobs_read", counts.get("cohort_jobs", 0))
    counted = None
    seconds = backlog.ON_BATTERY if battery_paused(counts) else backlog.COUNT_SECONDS
    try:
        counted = backlog.count_windows(seconds)
    except Exception:
        logger.exception("could not count the waiting windows")
    flow.update(queue_flow.capacity_metrics(flow, work, read, counted))
    try:
        flow["drain_deficit_7d_h"] = queue_flow.drain_deficit(flow)
        if flow["drain_s_per_window"] is None and flow["backlog_windows"]:
            if (seconds := queue_flow.last_window_seconds()) is not None:
                flow["backlog_drain_h"] = round(flow["backlog_windows"] * seconds / 3600, 1)
    except Exception:  # noqa: BLE001 — historical telemetry is optional
        logger.exception("capacity history failed")
        flow["drain_deficit_7d_h"] = None
    counts["capacity"] = flow


def _note_alerts(counts: dict[str, Any]) -> None:
    """``counts["alerts"]``: what broke, in the words of the morning push, for the owner's status
    page (kbcore.session_board). A list, so meta only and for the owner alone. No test question
    is in it: of a red search test it has the line with the numbers."""
    try:
        alerts = health_alert_lines(counts) + backup_alert_lines(counts)
        alerts += disk_lines(counts) + drive_alert_lines(counts)
        if counts.get("eval_regression") or counts.get("eval_regression_open"):
            alerts.append(_eval_red_line(counts))
    except Exception:  # noqa: BLE001 — a report without them is still written
        logger.exception("the alerts of this run were not noted")
        return
    counts["alerts"] = alerts


def _write_report(counts: dict[str, Any]) -> int:
    if retaken := lock_retaken():  # a re-take after the last step still reaches the report
        counts["advisory_lock_retaken"] = retaken
    if cut := llm_caps.take_counts():  # KB 68363: this run's replies a length limit stopped
        counts["llm_reply_cut"] = cut
    if rest := triage_rest.take_counts():  # KB 68379: a dict, so meta only (never the body)
        counts["triage_rest"] = rest
    if unjudged := evidence.take_counts():  # KB 68380: judge replies that named no side
        counts["evidence_no_verdict"] = unjudged
    counts["ensemble_yield"] = ensemble_yield.snapshot()
    digest._note_search_misses(counts)
    digest._note_top_recall(counts)
    if repairs := resend_alert_lines(counts.get("resend_summary")):
        counts["resend_repairs"] = repairs
    _capacity(counts)
    for key, filename in (("backup", "backup-last.json"), ("restore_drill", "restore-drill.json")):
        try:
            value = json.loads((settings.kb_state_dir.expanduser() / filename).read_text())
            if isinstance(value, dict):
                counts[key] = value
        except FileNotFoundError:
            counts[key] = {"missing": True}
        except (OSError, ValueError, UnicodeError):
            pass  # Optional telemetry must never prevent a report.
    if settings.kb_status_days > 0:
        _note_alerts(counts)
    ts = datetime.now(UTC)
    # BODY = scalar counts ONLY (review #9a follow-up, 2026-09-09). The body is
    # chunked + embedded like any item; nested telemetry (per-case ranks keyed by
    # the golden QUERY TEXT, id lists, tallies) belongs in meta alone — dumping
    # it here put all 52 golden queries verbatim into every nightly report, and
    # four reports then outranked the real answers (hit@5 0.981 -> 0.923). E2
    # adds no body line: its scalars are meta-only too (kbcore.report_meta).
    body = "Nightly consolidation report\n\n" + "\n".join(
        f"- {k}: {v}" for k, v in report_meta.body_scalars(counts).items()
    )

    def store(defer: bool = False) -> int | None:
        return ingest(
            "kb-system",
            "report",
            f"Consolidation report {ts.date().isoformat()}",
            body,
            kind="chat",
            uri=f"report:{ts.isoformat()}",
            trust="verified",
            meta={"consolidation": True, **counts},
            defer_report_embedding=defer,
        )

    try:
        return store()
    except EmbedderUnavailable:
        logger.warning("saving the report without vectors", exc_info=True)
        counts["report_embedding_deferred"] = True
        if settings.kb_status_days > 0:
            _note_alerts(counts)
        return store(defer=True)
