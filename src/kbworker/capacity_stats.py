"""Landed-window capacity measurements, kept out of report body scalars."""

from typing import Any

from kbcore.chunk import count_tokens


def tokens(text: str) -> int:
    """Count the assembled window with the same tokenizer used for fitting."""
    return count_tokens(text)


def group(rows: list[dict[str, Any]], windows: int) -> dict[str, Any]:
    """Capture raw UTF-8 bytes and window geometry of the pinned group."""
    return {
        "bytes": sum(len(row["content"].encode("utf-8")) for row in rows),
        "windows": windows,
        "counted": False,
    }


def landed(state: dict[str, Any], job: dict[str, Any], stats: dict[str, Any]) -> None:
    """Book only successful windows, including partial and resumed groups."""
    group_data = state.get("capacity")
    if group_data is None:
        return
    work = stats.setdefault(
        "capacity_work",
        {"tokens": 0, "attributed_bytes": 0.0, "sample_bytes": 0, "sample_windows": 0, "groups": 0},
    )
    work["tokens"] += job.get("window_tokens", 0)
    work["attributed_bytes"] += group_data["bytes"] / group_data["windows"]
    if not group_data["counted"]:
        work["sample_bytes"] += group_data["bytes"]
        work["sample_windows"] += group_data["windows"]
        work["groups"] += 1
        group_data["counted"] = True
