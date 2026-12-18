"""kbcore.mail_notice — putting a message into a mailbox for somebody else: a member's copy of
a channel post, and short notices from the KB itself.

Notices say what the owner decided about a channel, and that a post was taken off a board.
Their sender is the word ``kb``. No session can have that address: every real one contains a
slash.
"""

from __future__ import annotations

from uuid import uuid4

import psycopg

KB_ADDRESS = "kb"


def lock_sending(conn: psycopg.Connection) -> None:
    """One send at a time for the whole KB: the hourly count and the receiver's next number
    cannot be raced, and messages become visible in the order of their ids. Everything that
    sends takes this lock before it changes any row, so two of them cannot block each other."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('kbcore.mail.send', 21))")


def deliver(
    conn: psycopg.Connection,
    address: str,
    subject: str,
    body: str,
    *,
    sender: str = KB_ADDRESS,
    sent_by: str = KB_ADDRESS,
    urgent: bool = False,
    post_id: int | None = None,
) -> None:
    """One message into one mailbox, with the receiver's next number."""
    lock_sending(conn)
    conn.execute(
        """
        INSERT INTO mail_messages (client_id, from_address, from_project, sent_by, to_address,
                                   to_project, subject, body, urgent, post_id, seq)
        VALUES (%(id)s, %(from)s, split_part(%(from)s, '/', 1), %(by)s, %(to)s,
                split_part(%(to)s, '/', 1), %(subject)s, %(body)s, %(urgent)s, %(post)s,
                (SELECT COALESCE(max(seq), 0) + 1 FROM mail_messages WHERE to_address = %(to)s))
        """,
        {
            "id": uuid4().hex,
            "from": sender,
            "by": sent_by,
            "to": address,
            "subject": subject,
            "body": body,
            "urgent": urgent,
            "post": post_id,
        },
    )
