"""kbworker.silence_watch — one push when the nightly pass sends nothing at all.

The pass pushes its own digest as its last act, and systemd reports only a unit that fails.
A pass that hangs, or a timer that never starts one, is therefore silent for as long as
nobody misses the message. kb-worker runs all day, so its loop asks how old the newest
nightly report is and says so once it passes ``KB_SILENCE_ALERT_HOURS``.

ONE PUSH PER INCIDENT. An incident is "no report since THAT one": the marker
``$KB_STATE_DIR/nightly-silence.json`` names the report the owner was told about, so a
restart of the worker does not repeat the push, and the next report ends the incident by
itself. A push that was refused or never got through leaves no marker and is tried again. One
that was sent and only got no answer in time counts as told, or it would come every ten minutes.

The loop has one thread: while it runs a requested pass or a deep search, this check waits.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kbcore import consolidation, drainsched, notify
from kbcore.config import settings

logger = logging.getLogger("kbworker.watcher")

CHECK_INTERVAL = 600.0  # seconds between two looks; the limit is counted in days
MARKER = "nightly-silence.json"

# The report last told about, also kept here: a state folder that cannot be written (a full
# disk) must not turn one push into one every ten minutes.
_told: str | None = None


def _marker_path() -> Path:
    return Path(settings.kb_state_dir).expanduser() / MARKER


def _already_told(report: str) -> bool:
    if _told == report:
        return True
    try:
        marker = json.loads(_marker_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(marker, dict) and marker.get("report_at") == report


def _remember(report: str, now: datetime) -> None:
    global _told
    _told = report
    path = _marker_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps({"report_at": report, "told_at": now.isoformat()}), encoding="utf-8"
        )
        tmp.replace(path)
    except OSError:
        logger.warning("%s not writable; a restart may repeat the push", path, exc_info=True)


def _limit(last: datetime, now: datetime) -> timedelta:
    """How old the newest report may be. A day longer if the wait touches a day without a
    deadline: there one pass may read for two days before it reports."""
    limit = timedelta(hours=settings.kb_silence_alert_hours)
    day, today = last.astimezone(), now.astimezone().date()
    while day.date() <= today:
        if drainsched.is_unbounded_day(day):
            return limit + timedelta(days=1)
        day += timedelta(days=1)
    return limit


def check(now: datetime | None = None) -> bool:
    """Push the alert if the newest nightly report is too old; True iff one was sent.

    Never raises: a database that is down for a moment is no answer, so it is no alarm
    either. A server that never wrote a report has nothing to miss and stays silent.
    """
    if settings.kb_silence_alert_hours <= 0:
        return False
    now = now or datetime.now(UTC)
    try:
        last = consolidation.last_consolidation_at()
        if last is None or now - last <= _limit(last, now):
            return False
        report = last.astimezone(UTC).isoformat()
        if _already_told(report):
            return False
        age = (now - last).total_seconds() / 3600
        sent = notify.push_digest(
            [
                f"ALERT: no nightly report since {last.astimezone():%Y-%m-%d %H:%M} ({age:.0f} h)",
                "The pass did not start, hangs, or is still reading: systemctl --user status "
                "kb-consolidate.service kb-consolidate.timer",
            ],
            title="KB ALERT",
            priority="high",
            unanswered=True,
        )
        if sent:
            _remember(report, now)
            logger.warning("no nightly report since %s; the owner was told", report)
        return sent
    except Exception:  # noqa: BLE001 — a look at the clock may never stop the worker
        logger.warning("nightly silence check failed; asked again later", exc_info=True)
        return False
