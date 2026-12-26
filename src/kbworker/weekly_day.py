"""kbworker.weekly_day — whether this run is the one that writes the weekly report.

Split from :mod:`kbworker.weekly` for the 300-line ratchet: a question about the calendar only.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from kbcore.config import settings
from kbcore.drainsched import _DAYS  # the ONE mon..sun table (no second copy)

logger = logging.getLogger("kbworker.weekly")


def in_run(started_at: object, now: datetime | None = None) -> bool:
    """Whether a run that began at ``started_at`` (ISO text, or None) and ends ``now`` touches
    the LOCAL weekday ``kb_weekly_day``.

    The end alone is not enough: the weekend pass that finished on Monday at 02:54 wrote no
    weekly report. A second run of the same week is the caller's to skip. A malformed knob is
    OFF, with one warning: the failure mode of ON is a bogus weekly item every single night.
    """
    now = now or datetime.now()
    if (last := latest(now)) is None:
        logger.warning(
            "KB_WEEKLY_DAY %r is not one of mon..sun — the weekly report is OFF",
            settings.kb_weekly_day,
        )
        return False
    try:
        began = datetime.fromisoformat(str(started_at)).astimezone().date()
    except ValueError:
        began = now.date()
    return began <= last


def missed(prior: datetime, now: datetime | None = None) -> bool:
    """Whether the day went by without a report since the one of ``prior`` (local times): the
    server was off, or the pass did not get that far. Then the next pass that ends writes it."""
    last = latest(now or datetime.now())
    return last is not None and latest(prior) < last


def latest(now: datetime) -> date | None:
    """The last ``kb_weekly_day`` on or before ``now`` (a local time); None if the knob is
    malformed. Two runs with the same answer belong to the same weekly report: counting six
    days instead skipped a week when one report came late on Monday and the next pass ended
    early on Sunday."""
    day = _DAYS.get((settings.kb_weekly_day or "").strip().lower())
    return None if day is None else now.date() - timedelta(days=(now.weekday() - day) % 7)
