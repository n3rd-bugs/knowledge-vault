"""Phone-sized backup facts and alerts from report metadata, in the owner's local time."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from kbcore import config
from kbcore.drainsched import _DAYS  # the ONE mon..sun table, as in kbworker.weekly

DUMP_MAX_HOURS = 30  # A missed nightly backup needs attention.
OFFSITE_MAX_DAYS = 3  # Boot-only backups do not push offsite.
DRILL_MAX_DAYS = 35  # Allow a monthly drill a few days of slack.
LEG_FRESH = timedelta(days=1)  # The result of a copy older than this shows its date.
CHANGE_SHOWN = timedelta(days=3)  # One lost push must not be the only word of a new destination.


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
        return at.astimezone(UTC) if at.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _safe(value: str, limit: int = 100) -> str:
    return " ".join(value.split()).encode("ascii", "replace").decode("ascii")[:limit]


def _valid(backup: Any) -> bool:
    return isinstance(backup, Mapping) and _instant(backup.get("ended_at")) is not None


def _paged(result: Any, at: Any, now: datetime) -> bool:
    """A run or upload that failed since the last morning has sent its own page (OnFailure).
    After an older failure nothing ran, so nothing has paged since."""
    done = _instant(at)
    return result == "failed" and bool(done) and now - done <= timedelta(hours=DUMP_MAX_HOURS)


def _weekly_day(counts: Mapping[str, Any], now: datetime) -> bool:
    """Whether this pass touched the local day of the weekly report. A drill is owed for weeks,
    not since last night, so its alert comes once a week. A weekend pass can end on Monday."""
    weekday = _DAYS.get((config.settings.kb_weekly_day or "").strip().lower())
    first = (_instant(counts.get("run_started_at")) or now).astimezone().date()
    days = range((now.astimezone().date() - first).days + 1)
    return any((first + timedelta(days=n)).weekday() == weekday for n in days)


def backup_alert_lines(
    counts: Mapping[str, Any], now: datetime | None = None, *, unpaged: bool = False
) -> list[str]:
    """The alerts about backups. ``unpaged`` keeps only those that no failed unit has paged for:
    they make the push a KB ALERT (kbworker.digest), the others would alarm twice."""
    now = now or datetime.now(UTC)
    backup, drill = counts.get("backup"), counts.get("restore_drill")
    lines: list[str] = []
    if isinstance(backup, Mapping) and backup.get("missing") is True:
        lines.append("ALERT: no backup record")
    if _valid(backup):
        skip = unpaged and _paged(backup.get("result"), backup["ended_at"], now)
        if isinstance(why := backup.get("suspect"), str) and not skip:
            lines.append(f"ALERT: suspect backup, kept aside: {_safe(why, 200)}")
        elif backup.get("result") == "failed" and not skip:
            # The parts that it never reached still show their last result, which reads like a
            # good night.
            lines.append("ALERT: the last backup run failed")
        dump = _instant(backup.get("last_dump_at"))
        if not skip and (
            (dump and now - dump > timedelta(hours=DUMP_MAX_HOURS))
            or (
                backup.get("last_dump_at") is None
                and now - _instant(backup["ended_at"]) > timedelta(hours=DUMP_MAX_HOURS)
            )
        ):
            lines.append("ALERT: backup dump older than 30h")
        settings = backup.get("settings")
        if isinstance(settings, Mapping) and settings.get("state") in (
            "failed",
            "skipped",
            "partial",
        ):
            lines.append(f"ALERT: backup settings {settings['state']}")
        pushed, leg = _instant(backup.get("last_offsite_at")), backup.get("offsite")
        if unpaged and isinstance(leg, Mapping):
            skip = skip or _paged(leg.get("state"), leg.get("at") or backup["ended_at"], now)
        if (
            backup.get("offsite_enabled") is True
            and not skip
            and (
                (pushed and now - pushed > timedelta(days=OFFSITE_MAX_DAYS))
                or (
                    backup.get("last_offsite_at") is None
                    and (enabled_at := _instant(backup.get("offsite_enabled_at")))
                    and now - enabled_at > timedelta(days=OFFSITE_MAX_DAYS)
                )
            )
        ):
            lines.append("ALERT: no successful offsite push in 3d")
        old, new = backup.get("dest_previous"), backup.get("destination")
        changed = _instant(backup.get("dest_changed_at"))
        if (
            changed
            and now - changed <= CHANGE_SHOWN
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
                day = changed.astimezone().date()
                lines.append(f"ALERT: offsite destination changed {day}: " + ", ".join(changes))
    if isinstance(drill, Mapping):
        at = _instant(drill.get("time"))
        if at and drill.get("result") == "failed" and not unpaged:
            lines.append("ALERT: restore drill failed")
        if _weekly_day(counts, now):
            if drill.get("missing") is True:
                lines.append("ALERT: no restore drill on record")
            elif at and now - at > timedelta(days=DRILL_MAX_DAYS):
                lines.append("ALERT: restore drill older than 35d")
            # A drill of the copies on this disk came after it, and says nothing about the others.
            failed = drill.get("mode") != "offsite" and _instant(drill.get("offsite_failed_at"))
            if failed and _valid(backup) and backup.get("offsite_enabled") is True:
                day = failed.astimezone().date()
                lines.append(f"ALERT: the last proof of the offsite copy failed on {day}")
    return lines


def backup_fact_lines(
    counts: Mapping[str, Any], now: datetime | None = None, tz: tzinfo | None = None
) -> list[str]:
    """One compact fact line for valid backup and drill snapshots. ``tz`` None = local time."""
    now = now or datetime.now(UTC)
    backup, drill = counts.get("backup"), counts.get("restore_drill")
    parts: list[str] = []
    if _valid(backup):
        size, made = backup.get("dump_bytes"), _instant(backup.get("last_dump_at"))
        if made and isinstance(size, int) and not isinstance(size, bool) and 0 <= size < 10**18:
            at = made.astimezone(tz)
            clock = "%H:%M" if at.date() == now.astimezone(tz).date() else "%Y-%m-%d %H:%M"
            parts.append(f"dump {size / 1_000_000_000:.1f} GB {at:{clock}}")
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
                    text += f" on {done.astimezone(tz).date()}"
                parts.append(text)
        if proven := _instant(backup.get("offsite_proven_at")):
            parts.append(f"offsite path last proven {proven.astimezone(tz).date()}")
        if backup.get("offsite_enabled") is False:
            parts.append("offsite disabled")
    if isinstance(drill, Mapping) and drill.get("missing") is True:
        parts.append("drill: no record")
    elif (
        isinstance(drill, Mapping)
        and (at := _instant(drill.get("time")))
        and drill.get("result") in ("pass", "failed")
    ):
        parts.append(f"drill {at.astimezone(tz).date()} {drill['result']}")
        if (
            drill.get("mode") == "offsite"
            and drill.get("result") == "pass"
            and not (isinstance(backup, Mapping) and _instant(backup.get("offsite_proven_at")))
        ):
            parts.append(f"offsite path last proven {at.astimezone(tz).date()}")
    lines = ["backup: " + ", ".join(parts)] if parts else []
    return lines + _proof_line(counts, now, tz)


def _proof_line(counts: Mapping[str, Any], now: datetime, tz: tzinfo | None) -> list[str]:
    """Once a week: nobody has opened the offsite copy with the owner's key for too long."""
    days, backup = config.settings.kb_offsite_proof_days, counts.get("backup")
    if days <= 0 or not _valid(backup) or backup.get("offsite_enabled") is not True:
        return []
    drill = counts.get("restore_drill")
    drill = drill if isinstance(drill, Mapping) else {}
    dates = [backup.get("offsite_proven_at"), drill.get("offsite_proven_at")]
    if (drill.get("mode"), drill.get("result")) == ("offsite", "pass"):
        dates.append(drill.get("time"))
    proven = max(filter(None, map(_instant, dates)), default=None)
    if not _weekly_day(counts, now) or (proven and now - proven <= timedelta(days=days)):
        return []
    last = f"not opened since {proven.astimezone(tz).date()}" if proven else "never opened"
    return [f"offsite copy: {last}, bring the key: scripts/offsite_proof.sh"]
