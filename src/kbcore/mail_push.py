"""kbcore.mail_push — tells the owner's phone about new mail for a mailbox that a claude.ai
chat used lately (owner decision 2026-12-19: nothing can wake such a chat), and always for the
hub, which has no session that could see the mail.

The push names the mailbox and never holds a subject or text. Ordinary mail pushes at most once
in ``QUIET_MINUTES`` for each mailbox, unless a chat has looked since; urgent mail always. The
KB's own notices (somebody was let into a channel) do not push: the owner has just done that.
"""

from __future__ import annotations

import logging
import threading

import psycopg

from kbcore import notify
from kbcore.config import settings
from kbcore.mail_identity import hub

log = logging.getLogger("kbcore.mail_push")
QUIET_MINUTES = 10


def always(address: str) -> bool:
    """New mail for this mailbox is announced whenever it comes, also if no chat used it lately."""
    on = settings.kb_mail_push_hours > 0 and settings.kb_notify_url and settings.kb_notify_topic
    return bool(on) and address == hub()


def due(conn: psycopg.Connection, addresses: list[str], urgent: bool) -> list[str]:
    """Which of these mailboxes get a push for what this transaction delivers to them."""
    if settings.kb_mail_push_hours <= 0 or not addresses:
        return []
    rows = conn.execute(
        """
        UPDATE mail_boxes SET app_pushed_at = now()
         WHERE address = ANY(%s)
           AND (address = %s OR app_seen_at > now() - make_interval(hours => %s))
           AND (%s OR app_pushed_at IS NULL OR app_pushed_at < now() - make_interval(mins => %s))
        RETURNING address
        """,
        (addresses, hub(), settings.kb_mail_push_hours, urgent, QUIET_MINUTES),
    ).fetchall()
    return sorted(r[0] for r in rows)


def push(addresses: list[str], urgent: bool) -> None:
    """Send it beside the caller: a slow or dead push service must not hold up the mail. Call
    this after the transaction, so that nobody is told about mail that was not stored."""
    if addresses:
        threading.Thread(target=_push, args=(addresses, urgent), daemon=True).start()


def _push(addresses: list[str], urgent: bool) -> None:
    kind = "New URGENT mail" if urgent else "New mail"
    try:
        notify.push_digest(
            [f"{kind} for {a}" for a in addresses],
            title="KB mail",
            priority="high" if urgent else "default",
        )
    except Exception:  # noqa: BLE001 — the mail is stored; the push is only a courtesy
        log.warning("push about new mail failed", exc_info=True)
