"""Per-run extraction contributions, observed after judging without changing the plan."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from kbcore.triage_sql import JUDGE_DOUBTED

if TYPE_CHECKING:
    from kbworker.judging import EnsemblePlan

_COUNTS: dict[str, dict[str, int]] = {}
# A single find survives, or a judge rejected it, or the judge gave no verdict. Two of the
# counts overlap with the survivors: ``judge_doubted`` (the primary's, which the second judge
# found unsupported) and the primary's part of ``judge_no_verdict``.
_KEYS = (
    "windows",
    "candidates",
    "usable",
    "clusters",
    "sole_survivors",
    "judge_calls_saved",
    "judge_rejected",
    "judge_doubted",
    "judge_no_verdict",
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
                    silent = bool(entry.get("no_verdict"))
                    row["judge_no_verdict"] += silent
                    row["judge_doubted"] += entry.get("verified_by") == JUDGE_DOUBTED
                    if entry["survives"] and not any(
                        j.entry is entry and j.fail_closed for j in plan.undecided
                    ):
                        row["sole_survivors"] += 1
                    elif not entry["survives"] and not silent:
                        row["judge_rejected"] += 1
                elif plan.primary in models and model != plan.primary:
                    row["judge_calls_saved"] += 1
