"""kbworker.digest_capacity — the two capacity lines of the nightly push (PLAN.md §7.3).

Rendering only, like every digest line: the numbers are the run's ``capacity`` figures
(:func:`kbworker.run_report._capacity`), and a run without them renders no line. Pure
ASCII, because the push goes to a phone. For example::

    queue: 227 MB waiting, oldest 3.1 d; 7-day in 95 MB/d, read 80 MB/d -> grows 15 MB/d
    models: 6.2 h, drain 41 s/window, loading 9 min; gemma4:12b 2.1 h, qwen3:14b 1.8 h,
    gemma3:12b 1.5 h, +2 more 48 min; embed 18 min    (the models line is one line)
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

TOP_MODELS = 3  # models named one by one; the rest are summed


def _mb(value: float) -> str:
    places = 2 if abs(value) < 1 else 1 if abs(value) < 10 else 0
    return f"{value:.{places}f} MB"


def _time(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 60:.0f} min" if seconds >= 60 else f"{seconds:.0f} s"


def capacity_lines(counts: Mapping[str, Any]) -> list[str]:
    """The queue line and the model line, each only when the run carries its figures."""
    cap = counts.get("capacity")
    lines = (
        [line for line in (_queue_line(cap), _model_line(cap)) if line]
        if isinstance(cap, Mapping)
        else []
    )
    yields = counts.get("ensemble_yield")
    if isinstance(yields, Mapping) and yields:
        parts = [
            f"{model} {data['sole_survivors'] / data['windows']:.1f}"
            for model, data in yields.items()
            if data.get("windows")
        ]
        if parts:
            silent = sum(data.get("judge_no_verdict", 0) for data in yields.values())
            tail = f"; judges silent on {silent}" if silent else ""
            lines.append("yield: " + ", ".join(parts) + " sole kept/window" + tail)
    return lines


def _queue_line(cap: Mapping[str, Any]) -> str | None:
    pending = cap.get("pending_mb")
    if pending is None:
        return None
    rows = cap.get("pending_rows")
    waiting = bool(rows) if rows is not None else pending > 0  # a few kB is not "empty"
    text = f"queue: {_mb(pending)} waiting" if waiting else "queue: empty"
    if waiting and (hours := cap.get("oldest_pending_h")) is not None:
        text += f", oldest {hours / 24:.1f} d"
    hours = cap.get("backlog_drain_h")
    if (windows := cap.get("backlog_windows")) is not None and (
        hours is not None or cap.get("backlog_counted")
    ):
        mark = "" if cap.get("backlog_counted") else "~"
        text += f"; backlog {mark}{windows} windows"
        if hours is not None:
            text += f" ~{hours:g} h"
    rate_in, rate_out = cap.get("in_mb_per_day"), cap.get("read_mb_per_day")
    if rate_in is None or rate_out is None:
        return text
    text += f"; {cap.get('window_days', 7)}-day in {_mb(rate_in)}/d, read {_mb(rate_out)}/d"
    days = cap.get("days_to_clear")
    if waiting and days is not None:
        return text + f" -> empty in {days:.1f} d"
    if waiting and rate_in > rate_out:
        return text + f" -> grows {_mb(rate_in - rate_out)}/d"
    return text


def _model_line(cap: Mapping[str, Any]) -> str | None:
    total, embed = cap.get("model_s") or 0, cap.get("embed_s") or 0
    if total <= 0 and embed <= 0:
        return None
    head = f"models: {_time(total)}"
    if (per_window := cap.get("drain_s_per_window")) is not None:
        head += f", drain {per_window:g} s/window"
    if (load := cap.get("load_s") or 0) > 0:
        head += f", loading {_time(load)}"
    models = list((cap.get("by_model") or {}).items())
    named = [f"{m} {_time(s)}" for m, s in models[:TOP_MODELS]]
    if rest := models[TOP_MODELS:]:
        named.append(f"+{len(rest)} more {_time(sum(s for _, s in rest))}")
    parts = [head] + ([", ".join(named)] if named else [])
    if embed > 0:
        parts.append(f"embed {_time(embed)}")
    return "; ".join(parts)
