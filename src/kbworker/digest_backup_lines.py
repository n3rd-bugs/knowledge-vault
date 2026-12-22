"""Phone-sized backup facts and alerts from report metadata."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

DUMP_MAX_HOURS = 30  # A missed nightly backup needs attention.
OFFSITE_MAX_DAYS = 3  # Boot-only backups do not push offsite.
DRILL_MAX_DAYS = 35  # Allow a monthly drill a few days of slack.
LEG_FRESH = timedelta(days=1)  # An archive or offsite result older than this shows its date.


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
        return at.astimezone(UTC) if at.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _safe(value: str) -> str:
    return " ".join(value.split()).encode("ascii", "replace").decode("ascii")[:100]


def _valid(backup: Any) -> bool:
    return isinstance(backup, Mapping) and _instant(backup.get("ended_at")) is not None


def backup_alert_lines(counts: Mapping[str, Any], now: datetime | None = None) -> list[str]:
    """Alerts for conditions not reliably surfaced by systemd OnFailure."""
    now = now or datetime.now(UTC)
    backup, drill = counts.get("backup"), counts.get("restore_drill")
    lines: list[str] = []
    if isinstance(backup, Mapping) and backup.get("missing") is True:
        lines.append("ALERT: no backup record")
    if _valid(backup):
        dump = _instant(backup.get("last_dump_at"))
        if (dump and now - dump > timedelta(hours=DUMP_MAX_HOURS)) or (
            backup.get("last_dump_at") is None
            and now - _instant(backup["ended_at"]) > timedelta(hours=DUMP_MAX_HOURS)
        ):
            lines.append("ALERT: backup dump older than 30h")
        settings = backup.get("settings")
        if isinstance(settings, Mapping) and settings.get("state") in (
            "failed",
            "skipped",
            "partial",
        ):
            lines.append(f"ALERT: backup settings {settings['state']}")
        pushed = _instant(backup.get("last_offsite_at"))
        if backup.get("offsite_enabled") is True and (
            (pushed and now - pushed > timedelta(days=OFFSITE_MAX_DAYS))
            or (
                backup.get("last_offsite_at") is None
                and (enabled_at := _instant(backup.get("offsite_enabled_at")))
                and now - enabled_at > timedelta(days=OFFSITE_MAX_DAYS)
            )
        ):
            lines.append("ALERT: no successful offsite push in 3d")
        old, new = backup.get("dest_previous"), backup.get("destination")
        previous = counts.get("backup_previous")
        changed = backup.get("dest_changed_at")
        if (
            _instant(changed)
            and isinstance(previous, Mapping)
            and previous.get("dest_changed_at") != changed
            and isinstance(old, Mapping)
            and isinstance(new, Mapping)
        ):
            changes = [
                f"{key} {_safe(old[key]) or '(none)'} -> {_safe(new[key]) or '(none)'}"
                for key in ("fingerprint", "remote", "account")
                if isinstance(old.get(key), str)
                and isinstance(new.get(key), str)
                and old[key] != new[key]
            ]
            if changes:
                lines.append("ALERT: offsite destination changed: " + ", ".join(changes))
    if isinstance(drill, Mapping) and (at := _instant(drill.get("time"))):
        if drill.get("result") == "failed":
            lines.append("ALERT: restore drill failed")
        elif drill.get("result") == "pass" and now - at > timedelta(days=DRILL_MAX_DAYS):
            lines.append("ALERT: restore drill older than 35d")
    return lines


def backup_fact_lines(counts: Mapping[str, Any], now: datetime | None = None) -> list[str]:
    """One compact fact line for valid backup and drill snapshots."""
    now = now or datetime.now(UTC)
    backup, drill = counts.get("backup"), counts.get("restore_drill")
    parts: list[str] = []
    if _valid(backup):
        size = backup.get("dump_bytes")
        if isinstance(size, int) and not isinstance(size, bool) and 0 <= size < 10**18:
            clock = _instant(backup["ended_at"]).strftime("%H:%M")
            parts.append(f"dump {size / 1_000_000_000:.1f} GB {clock}")
        for leg in ("settings", "archive", "offsite"):
            value = backup.get(leg)
            if isinstance(value, Mapping) and value.get("state") in (
                "ok",
                "failed",
                "skipped",
                "partial",
            ):
                text = f"{leg} {value['state']}"
                dest = backup.get("destination")
                if (
                    leg == "offsite"
                    and isinstance(dest, Mapping)
                    and isinstance(dest.get("remote"), str)
                    and dest["remote"]
                ):
                    text += f" ({_safe(dest['remote'])})"
                # A backup that skips this leg keeps its last result: say so once it is old.
                done = _instant(value.get("at"))
                if done and now - done > LEG_FRESH:
                    text += f" on {done.date()}"
                parts.append(text)
        if proven := _instant(backup.get("offsite_proven_at")):
            parts.append(f"offsite path last proven {proven.date()}")
        if backup.get("offsite_enabled") is False:
            parts.append("offsite disabled")
    if (
        isinstance(drill, Mapping)
        and (at := _instant(drill.get("time")))
        and drill.get("result") in ("pass", "failed")
    ):
        parts.append(f"drill {at.date()} {drill['result']}")
        if (
            drill.get("mode") == "offsite"
            and drill.get("result") == "pass"
            and not (isinstance(backup, Mapping) and _instant(backup.get("offsite_proven_at")))
        ):
            parts.append(f"offsite path last proven {at.date()}")
    return ["backup: " + ", ".join(parts)] if parts else []
