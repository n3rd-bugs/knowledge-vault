"""kbworker.digest_drive_lines — how long the room on the offsite account lasts.

The nightly backup reads the account after its uploads and works out the weeks that are left
(scripts/backup_status.py). Its record becomes one line of the weekly push, and an alert in the
morning when the room runs out. Rendering only, pure ASCII; no line without a reading, without
offsite copies or with ``KB_DRIVE_ALERT_WEEKS`` 0.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from kbcore.config import settings
from kbworker.digest_backup_lines import _instant

GB = 2**30  # as Google counts: its 2 TB are 2048 of these
NIGHTS = 3  # room for fewer nights than this is an alert, whatever the forecast says
OLD = timedelta(days=2)  # an older reading shows its date


def _numbers(record: Mapping[str, Any], *keys: str) -> dict[str, float]:
    """The values of ``keys`` that are numbers: a line never fails on a damaged status file."""
    found = {key: record.get(key) for key in keys}
    return {k: v for k, v in found.items() if isinstance(v, int | float) and v is not True}


def _reading(counts: Mapping[str, Any], now: datetime) -> tuple[dict[str, float], str] | None:
    """The numbers of the last reading, and what to put behind a line: its date once it is old."""
    backup = counts.get("backup")
    drive = backup.get("drive") if isinstance(backup, Mapping) else None
    at = _instant(drive.get("at")) if isinstance(drive, Mapping) else None
    if settings.kb_drive_alert_weeks <= 0 or at is None or not backup.get("offsite_enabled"):
        return None
    numbers = _numbers(drive, "total", "used", "free", "trashed", "weeks")
    if "weeks" in numbers:  # from today on, not from the day of the reading
        numbers["weeks"] = max(0.0, numbers["weeks"] - (now - at) / timedelta(weeks=1))
    return numbers, f" (read {at.astimezone().date()})" if now - at > OLD else ""


def _full_in(weeks: float) -> str:
    if weeks < 1:
        return "full in less than a week"
    if weeks > 104:
        return "full in more than 2 years"
    return f"full in about {weeks:.0f} week{'s' * (round(weeks) != 1)}"


def drive_line(counts: Mapping[str, Any], now: datetime | None = None) -> list[str]:
    """``Drive: 367 GB free of 2048, 93 GB in the trash, full in about 28 weeks``, or nothing."""
    if not (reading := _reading(counts, now or datetime.now(UTC))):
        return []
    drive, when = reading
    parts = []
    if "free" in drive and "total" in drive:
        parts.append(f"{drive['free'] / GB:.0f} GB free of {drive['total'] / GB:.0f}")
    elif "used" in drive:  # an account without a limit
        parts.append(f"{drive['used'] / GB:.0f} GB used")
    if drive.get("trashed"):
        parts.append(f"{drive['trashed'] / GB:.0f} GB in the trash")
    if "weeks" in drive:
        parts.append(_full_in(drive["weeks"]))
    return [f"Drive: {', '.join(parts)}{when}"] if parts else []


def drive_alert_lines(counts: Mapping[str, Any], now: datetime | None = None) -> list[str]:
    """One alert line when the room lasts fewer weeks than ``KB_DRIVE_ALERT_WEEKS``, or when the
    next nights do not fit. Like the alert about a full disk it does not raise the push."""
    reading = _reading(counts, now or datetime.now(UTC))
    if not reading or "free" not in reading[0]:
        return []
    drive, when = reading
    night = sum(_numbers(counts["backup"], "dump_bytes", "raw_bytes").values())
    if drive["free"] < NIGHTS * night:
        what = f"has no room for {NIGHTS} more nights"
    elif drive.get("weeks", settings.kb_drive_alert_weeks) < settings.kb_drive_alert_weeks:
        what = f"is {_full_in(drive['weeks'])}"
    else:
        return []
    return [f"ALERT: Drive {what}, {drive['free'] / GB:.1f} GB free{when}"]
