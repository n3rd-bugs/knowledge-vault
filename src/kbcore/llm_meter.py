"""kbcore.llm_meter — the model time of a run, by step and model (PLAN.md §7.3).

Every Ollama reply says how long the server spent on it: ``total_duration``,
``load_duration``, ``prompt_eval_duration`` and ``eval_duration`` (nanoseconds),
and how many tokens went in and came out (``prompt_eval_count``, ``eval_count``).
:func:`record` adds those up per (step, kind, model). A consolidation run empties
the table at its start (:func:`kbworker.run_report.reset_run_stats`) and its report
carries it as meta ``llm_time`` — a list, so never a body line (kbcore.report_meta).

Why the server's clock and not wall time: the capacity questions (where the GPU
hours of a night go, what one MB of queued text costs, what a second GPU would
take over) need the time each model actually worked, and wall time also holds
database work, waits and the other models of the same step.

The step is whatever :func:`kbworker.run_report._run_step` is running. It is a
module global and not a contextvar, because the drain's worker threads must see
it too; a call outside any step counts as ``"other"`` (the eval sentinel, which runs
outside ``_run_step``, books itself). A request that gets no reply (a timeout, a
refused connection) carries no timings and is not counted, and neither is the
embedding of the report itself: it is written after the table is taken.
"""

from __future__ import annotations

import threading
from typing import Any

_NS = 1e9
#: Ollama reply field -> table column. Durations arrive in nanoseconds.
_SECONDS = {
    "total_duration": "total_s",
    "load_duration": "load_s",
    "prompt_eval_duration": "prompt_s",
    "eval_duration": "gen_s",
}
_TOKENS = {"prompt_eval_count": "prompt_tok", "eval_count": "gen_tok"}
_COLUMNS = ("calls", *_SECONDS.values(), *_TOKENS.values())

_lock = threading.Lock()
_table: dict[tuple[str, str, str], dict[str, float]] = {}
_step = "other"


def set_step(name: str | None) -> str:
    """Book the following replies to step ``name`` (None: ``"other"``); return the
    step it replaces, so a nested step can put it back."""
    global _step
    outer, _step = _step, name or "other"
    return outer


def _number(value: Any) -> float:
    ok = isinstance(value, int | float) and not isinstance(value, bool) and value > 0
    return float(value) if ok else 0.0


def record(model: Any, data: Any, kind: str) -> None:
    """Add one reply's timings (``kind``: extractor, chat, embed, embed-fallback).
    Never raises: a body without timings, or no dict at all, adds nothing."""
    if not isinstance(data, dict):
        return
    key = (_step, kind, str(model or "?"))
    with _lock:
        row = _table.setdefault(key, dict.fromkeys(_COLUMNS, 0.0))
        row["calls"] += 1
        for field, column in _SECONDS.items():
            row[column] += _number(data.get(field)) / _NS
        for field, column in _TOKENS.items():
            row[column] += _number(data.get(field))


def take() -> list[dict[str, Any]]:
    """The table since the last call, most time first; then empty it."""
    with _lock:
        items = list(_table.items())
        _table.clear()
    rows = [
        {"step": step, "kind": kind, "model": model}
        | {c: round(v, 1) if c.endswith("_s") else int(v) for c, v in row.items()}
        for (step, kind, model), row in items
    ]
    return sorted(rows, key=lambda r: r["total_s"], reverse=True)


def figures(rows: list[dict[str, Any]], drain_step: str) -> dict[str, Any]:
    """What the report and the digest show of :func:`take`'s rows: the time of the
    models on this machine in all, while loading, in the drain step and per model,
    and apart from it the embedder's time (it may run on another machine)."""
    embed = [r for r in rows if str(r.get("kind", "")).startswith("embed")]
    local = [r for r in rows if r not in embed]
    by_model: dict[str, float] = {}
    for r in local:
        by_model[r["model"]] = by_model.get(r["model"], 0.0) + r["total_s"]
    return {
        "model_s": round(sum(r["total_s"] for r in local), 1),
        "load_s": round(sum(r["load_s"] for r in local), 1),
        "drain_model_s": round(sum(r["total_s"] for r in local if r["step"] == drain_step), 1),
        "embed_s": round(sum(r["total_s"] for r in embed), 1),
        "by_model": {m: round(s, 1) for m, s in sorted(by_model.items(), key=lambda x: -x[1])},
    }
