"""kbcore.mail — messages between Claude sessions (owner decision 2026-12-18).

An ADDRESS is ``project/machine`` or ``project/machine/label`` (several sessions on one
machine). It never changes when a session restarts, which is the point: the session
addresses used before did, and a pause announcement was lost that way.

Rules, all enforced here (Invariant 2):

* IDENTITY comes from the credential, never from an argument. The caller's project token
  (``<project>@<machine>``) fixes the project and machine of the sender's address; only
  the label is the caller's own claim. So a message proves its project and machine, not
  which session wrote it.
* The MASTER token cannot send or read mail. A message stamped "owner" could be mistaken
  for the owner's approval, and mail never carries approval.
* WHO MAY TALK: the same project, or two projects the owner keeps in one pool
  (:mod:`kbcore.mail_pools`), or anyone with the one mailbox that KB_MAIL_HUB names. Anyone
  else is told the mailbox does not exist. Sessions of any project can meet in a channel
  (:mod:`kbcore.mail_channels`).
* The body is stored and returned EXACTLY as sent, so a sender can sign it. Text that
  looks like a credential is therefore refused, never silently redacted.
* AT LEAST ONCE: reading does not mark a message read. The reader's side confirms after
  showing it, so a reply lost on the network shows the message again instead of losing it.
* A notice of the KB, and a booking that is over, need nothing from the reader. They are shown
  in one line, and confirming that closes them.
* Not knowledge: never embedded, searched, recalled or extracted. Nothing is deleted.
"""

from __future__ import annotations

import re
from datetime import datetime

import psycopg

from kbcore import mail_push, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_board import tell_next
from kbcore.mail_identity import Address, may_write, parse_address, touch, whoami
from kbcore.mail_message import CLOSES_ITSELF, COLS, ONLY_AN_END, Message
from kbcore.mail_notice import KB_ADDRESS, lock_sending
from kbcore.scrub import HIDDEN, scrub

MAX_SUBJECT_CHARS = 200
MAX_BODY_BYTES = 16 * 1024
# Labels are the sender's own claim, so one token also has a ceiling over all its labels.
TOKEN_LIMIT_FACTOR = 10

CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._:/-]{8,100}")


class MailLimit(InvalidOperation):
    """The sender used up its messages for this hour."""


def _check_limit(conn: psycopg.Connection, me: Address, urgent: bool) -> None:
    """Ordinary and urgent mail are counted apart, so neither can block the other."""
    ordinary = settings.kb_mail_hourly_limit
    if ordinary <= 0:
        raise MailLimit("sending session mail is switched off on this server")
    limit = settings.kb_mail_urgent_hourly_limit if urgent else ordinary
    by_address, by_token = conn.execute(
        """
        SELECT count(*) FILTER (WHERE from_address = %s), count(*)
          FROM mail_messages
         WHERE (from_address = %s OR starts_with(from_address, %s))
           AND urgent = %s AND created_at > now() - interval '1 hour' AND post_id IS NULL
        """,
        (str(me), me.verified, f"{me.verified}/", urgent),
    ).fetchone()
    kind = "urgent messages" if urgent else "messages"
    if by_address >= limit:
        raise MailLimit(f"not sent: {me} has used its {limit} {kind} for this hour")
    if by_token >= limit * TOKEN_LIMIT_FACTOR:
        raise MailLimit(
            f"not sent: all sessions on {me.verified} together have used their "
            f"{limit * TOKEN_LIMIT_FACTOR} {kind} for this hour"
        )


def check_text(subject: str, body: str) -> str:
    subject = " ".join(subject.split())
    if not subject or len(subject) > MAX_SUBJECT_CHARS:
        raise InvalidOperation(f"a subject is 1 to {MAX_SUBJECT_CHARS} characters, on one line")
    size = len(body.encode("utf-8"))
    if not body.strip() or size > MAX_BODY_BYTES:
        raise InvalidOperation(
            f"a message is 1 to {MAX_BODY_BYTES} bytes (this one is {size}). Put longer text in "
            "a file and send its path and SHA-256."
        )
    for field, text in (("subject", subject), ("body", body)):
        clean, found = scrub(text, HIDDEN)
        if found:
            lines = zip(text.split("\n"), clean.split("\n"), strict=False)
            line = next((i for i, (a, b) in enumerate(lines, 1) if a != b), 1)
            raise InvalidOperation(
                f"not sent: {field} line {line} contains something that must not be stored "
                f"({', '.join(sorted(found))}). Remove it and send again."
            )
    return subject


def send(
    to: str | None,
    subject: str,
    body: str,
    client_id: str,
    *,
    project: str | None = None,
    label: str = "",
    urgent: bool = False,
    reply_to: int | None = None,
) -> tuple[Message, bool]:
    """Store one message; returns ``(message, already_sent)``.

    Without ``to``, a reply goes back to the sender of ``reply_to``. Repeating a
    ``client_id`` returns the first message and stores nothing.
    """
    me = whoami(project, label)
    if not CLIENT_ID_RE.fullmatch(client_id):
        raise InvalidOperation("a message id is 8 to 100 letters, digits or . _ : / -")
    subject = check_text(subject, body)
    with transaction() as conn:
        lock_sending(conn)
        if reply_to is not None:
            origin = conn.execute(
                "SELECT from_address, to_address FROM mail_messages WHERE id = %s", (reply_to,)
            ).fetchone()
            if origin is None or str(me) not in origin:
                raise NotFound(f"message {reply_to} is not in this mailbox")
            if KB_ADDRESS in origin:
                raise InvalidOperation("a notice from the KB cannot be answered")
            to = to or (origin[0] if origin[1] == str(me) else origin[1])
        if not to:
            raise InvalidOperation("say who the message is for")
        dest = parse_address(to)
        prior = conn.execute(
            f"SELECT {COLS} FROM mail_messages WHERE from_address = %s AND client_id = %s",  # noqa: S608 — constant columns
            (str(me), client_id),
        ).fetchone()
        if prior is not None:
            msg = Message(*prior)
            sent_before = (msg.to_address, msg.subject, msg.body, msg.urgent)
            if sent_before != (str(dest), subject, body, urgent):
                raise InvalidOperation("that message id was already used for a different message")
            return msg, True
        if dest == me:
            raise InvalidOperation("that is this session's own mailbox")
        if not may_write(conn, me, dest):
            # One answer for "no such mailbox" and "not in your pool": no oracle.
            raise NotFound(f"there is no mailbox {dest} that {me} can write to")
        _check_limit(conn, me, urgent)
        touch(conn, me, None)  # whoever sends can be answered, even before it checks its mail
        row = conn.execute(
            f"""
            INSERT INTO mail_messages (client_id, from_address, from_project, sent_by, to_address,
                                       to_project, subject, body, urgent, reply_to, seq)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    (SELECT COALESCE(max(seq), 0) + 1 FROM mail_messages WHERE to_address = %s))
            RETURNING {COLS}
            """,  # noqa: S608 — constant columns; every value is a parameter
            (
                client_id,
                str(me),
                me.project,
                scope.current().name,
                str(dest),
                dest.project,
                subject,
                body,
                urgent,
                reply_to,
                str(dest),
            ),
        ).fetchone()
        tell = mail_push.due(conn, [str(dest)], urgent)
    mail_push.push(tell, urgent)
    return Message(*row), False


def inbox(
    project: str | None = None,
    label: str = "",
    *,
    only_unread: bool = False,
    hold_seconds: int | None = None,
) -> tuple[Address, list[Message]]:
    """``(my address, every message not done yet)``, in the order of the receiver's numbers.

    Changes nothing but presence (``hold_seconds``: see :func:`mail_identity.touch`), and adds
    the notice that this session is next in line on a board. Call :func:`mark` for the messages
    the session has really been shown.
    """
    me = whoami(project, label)
    with transaction() as conn:
        tell_next(conn, me)
        touch(conn, me, hold_seconds)
        rows = conn.execute(
            f"SELECT {COLS} FROM mail_messages WHERE to_address = %s AND done_at IS NULL "  # noqa: S608 — constant columns
            "AND (NOT %s OR read_at IS NULL) ORDER BY seq",
            (str(me), only_unread),
        ).fetchall()
    return me, [Message(*row) for row in rows]


def unread_elsewhere(project: str | None = None, label: str = "") -> list[tuple[str, int, bool]]:
    """``(address, unread, any urgent)`` for the OTHER mailboxes of the caller's machine. A
    session that forgot its name would otherwise see an empty mailbox and nothing wrong. What
    closes itself does not count: a mailbox that nobody uses any more would collect it."""
    me = whoami(project, label)
    with connect() as conn:
        return conn.execute(
            f"""
            SELECT to_address, count(*), bool_or(urgent) FROM mail_messages
             WHERE done_at IS NULL AND read_at IS NULL AND to_address <> %s
               AND (to_address = %s OR starts_with(to_address, %s)) AND NOT {CLOSES_ITSELF}
             GROUP BY to_address ORDER BY to_address
            """,  # noqa: S608 — constant fragment
            (str(me), me.verified, f"{me.verified}/"),
        ).fetchall()


def unannounced(project: str | None = None, label: str = "") -> tuple[Address, int, int]:
    """``(my address, new messages, urgent ones)`` for a session that is not waiting for mail; 0
    while it is, because its ``wait`` announces them. Unlike :func:`inbox` this changes nothing,
    presence included: a session that types a prompt has not looked at its mail."""
    me = whoami(project, label)
    with connect() as conn:
        new, urgent = conn.execute(
            f"""
            SELECT count(*), count(*) FILTER (WHERE urgent) FROM mail_messages
             WHERE to_address = %(me)s AND done_at IS NULL AND read_at IS NULL
               AND NOT {ONLY_AN_END}
               AND NOT EXISTS (SELECT 1 FROM mail_boxes
                                WHERE address = %(me)s AND listening_until > now())
            """,  # noqa: S608 — constant fragment
            {"me": str(me)},
        ).fetchone()
    return me, new, urgent


def get(message_id: int, project: str | None = None, label: str = "") -> Message:
    """One message this address sent or received."""
    me = whoami(project, label)
    with connect() as conn:
        row = conn.execute(
            f"SELECT {COLS} FROM mail_messages WHERE id = %s AND %s IN (from_address, to_address)",  # noqa: S608 — constant columns
            (message_id, str(me)),
        ).fetchone()
    if row is None:
        raise NotFound(f"message {message_id} is not in this mailbox")
    return Message(*row)


def mark(
    ids: list[int], *, done: bool = False, project: str | None = None, label: str = ""
) -> list[int]:
    """Mark received messages read (shown) or done (handled). Idempotent: the first time
    stays. Returns the ids that are in this mailbox.

    One that closes itself is done as soon as it was shown. That does not count as read: the
    reader saw one line of it, and the sender of a booking must not think its text was read.
    """
    me = whoami(project, label)
    with transaction() as conn:
        rows = conn.execute(
            f"""
            UPDATE mail_messages
               SET read_at = CASE WHEN %(done)s OR NOT {CLOSES_ITSELF}
                                  THEN COALESCE(read_at, now()) ELSE read_at END,
                   done_at = CASE WHEN %(done)s OR {CLOSES_ITSELF}
                                  THEN COALESCE(done_at, now()) ELSE done_at END
             WHERE id = ANY(%(ids)s) AND to_address = %(me)s RETURNING id
            """,  # noqa: S608 — constant fragment
            {"done": done, "ids": ids, "me": str(me)},
        ).fetchall()
    return sorted(r[0] for r in rows)


def sent(project: str | None = None, label: str = "", *, limit: int = 20) -> list[Message]:
    """The newest messages this address sent, oldest first, with their read and done times."""
    me = whoami(project, label)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {COLS} FROM mail_messages WHERE from_address = %s AND post_id IS NULL "  # noqa: S608 — constant columns
            "ORDER BY id DESC LIMIT %s",
            (str(me), limit),
        ).fetchall()
    return [Message(*r) for r in reversed(rows)]


def usage(project: str | None = None, label: str = "") -> tuple[Address, int, int, datetime]:
    """``(my address, ordinary and urgent messages sent in the last hour, server time)``."""
    me = whoami(project, label)
    with connect() as conn:
        row = conn.execute(
            """
            SELECT count(*) FILTER (WHERE NOT urgent), count(*) FILTER (WHERE urgent), now()
              FROM mail_messages
             WHERE from_address = %s AND created_at > now() - interval '1 hour'
               AND post_id IS NULL
            """,
            (str(me),),
        ).fetchone()
    return me, row[0], row[1], row[2]
