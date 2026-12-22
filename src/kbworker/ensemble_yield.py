"""Per-run extraction contributions, observed after judging without changing the plan."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kbworker.judging import EnsemblePlan

_COUNTS: dict[str, dict[str, int]] = {}
_KEYS = (
    "windows",
    "candidates",
    "usable",
    "clusters",
    "sole_survivors",
    "judge_calls_saved",
    "judge_rejected",
)


def reset() -> None:
    """Discard the previous run's observations."""
    _COUNTS.clear()


def snapshot() -> dict[str, dict[str, int]]:
    """Return independent counters for the report."""
    return {model: values.copy() for model, values in _COUNTS.items()}


def record(plans: Sequence[EnsemblePlan]) -> None:
    """Count each planned window after judging, including unfinished judge calls."""
    for plan in plans:
        for model, candidates in plan.partial["candidates"].items():
            row = _COUNTS.setdefault(model, dict.fromkeys(_KEYS, 0))
            row["windows"] += 1
            row["candidates"] += candidates
            row["usable"] += plan.partial["usable"].get(model, 0)
        for entry in plan.plan:
            models = entry["found_by"]
            for model in models:
                row = _COUNTS.setdefault(model, dict.fromkeys(_KEYS, 0))
                row["clusters"] += 1
                if len(models) == 1:
                    if entry["survives"] and not any(
                        j.entry is entry and j.fail_closed for j in plan.undecided
                    ):
                        row["sole_survivors"] += 1
                    elif not entry["survives"]:
                        row["judge_rejected"] += 1
                elif plan.primary in models and model != plan.primary:
                    row["judge_calls_saved"] += 1
