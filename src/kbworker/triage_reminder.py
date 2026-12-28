"""kbworker.triage_reminder — twice a month the owner's phone says that a triage is due (§7.4).

``kb-triage-reminder.timer`` runs this on the 1st and the 15th. The nightly pass leaves alone what
the sessions see most, and only the owner can start a strong model on it, so nobody else would
notice that it piles up. Without a line there is nothing to do: fewer notes wait than one batch
holds, the last triage is not long over, or batches are switched off.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from kbcore import notify, review_batch, review_pairs, review_pairs_report
from kbcore.config import settings

logger = logging.getLogger("kbworker.triage_reminder")

TITLE = "KB: time for the triage"
#: Who did one in the middle of the month needs no reminder right after it.
SOON = timedelta(days=10)


def lines(now: datetime | None = None) -> list[str]:
    """What the push says; empty when no triage is due."""
    now = now or datetime.now(UTC)
    if settings.kb_review_batch_max <= 0:
        return []
    last = review_batch.last_done()
    if last and now - last < SOON:
        return []
    waiting = review_batch.shown_waiting(until=now)
    if len(waiting) < settings.kb_review_batch_max:
        return []
    share = sum(row.shown for row in waiting) / max(review_batch.places(now), 1)
    conflicts = review_pairs_report.pairs(len(review_pairs.ready()))
    return [
        f"{len(waiting):,} notes that your sessions were shown wait for a judge. They took "
        f"{share:.0%} of all places in the last 30 days.",
        *([f"Notes that contradict each other: {conflicts}."] if conflicts != "0 pairs" else []),
        'When you have tokens left, say to Claude Code on the server: "do the triage".',
    ]


def main() -> int:
    """Exit 1 only when the message was due and could not be sent."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    said = lines()
    if not said:
        logger.info("no triage is due")
        return 0
    logger.info("%s", " ".join(said))
    if not (settings.kb_notify_url and settings.kb_notify_topic):
        logger.info("no channel for messages is set (KB_NOTIFY_URL, KB_NOTIFY_TOPIC)")
        return 0
    # A message without an answer in time has most likely arrived: no reason for an alarm.
    return 0 if notify.push_until_sent(said, title=TITLE, unanswered=True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
