"""kbcore.mail_takeover — a claude.ai chat uses a session's mailbox (owner decision 2026-12-19).

claude.ai and its phone app reach the KB over MCP, where the owner signs in with Google and no
token proves a machine. Such a chat therefore acts for a mailbox that a session already has.
The user chooses which one, and every call names it, so nothing has to be remembered between
calls: it is checked each time.

What holds here:

- Only the owner's Google sign-in may do this. The master token, machine tokens and other
  people's Google accounts cannot.
- The stand-in can use mail and nothing else. It has no capability and no project.
- What it writes carries the mailbox's address, and the KB records and shows that it was
  written in a claude.ai chat (``sent_by``). No token can have such a name.
- It is still mail between sessions, never the owner's approval.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from kbcore import mail_channels, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_identity import STAND_IN, VIA_APP, Address, Peer, has_mailbox, parse_address


def _require_owner_sign_in() -> None:
    if not settings.kb_mail_over_mcp or scope.public_only():
        raise InvalidOperation("session mail over MCP is switched off on this server")
    p = scope.current()
    if not p.is_owner or p.via != scope.VIA_GOOGLE:
        raise InvalidOperation(
            "session mail over MCP needs the KB owner's Google sign-in. A session with a KB "
            "token uses kb-mail.sh."
        )


def available() -> list[tuple[Peer, list[str]]]:
    """Every mailbox a chat can act for, with its channels, the one used last first.
    ``waiting`` is how many of its messages are not done yet."""
    _require_owner_sign_in()
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT b.address, b.last_seen_at, COALESCE(b.listening_until > now(), false),
                   b.hold_seconds, count(m.id), b.purpose
              FROM mail_boxes b
              LEFT JOIN mail_messages m ON m.to_address = b.address AND m.done_at IS NULL
             GROUP BY b.address, b.last_seen_at, b.listening_until, b.hold_seconds, b.purpose
             ORDER BY b.last_seen_at DESC NULLS LAST, b.address
            """
        ).fetchall()
        boxes = [p for p in (Peer(*r) for r in rows) if has_mailbox(conn, parse_address(p.address))]
        channels = mail_channels.load(conn)
    return [(p, [c.name for c in channels if c.state(p.address) == "member"]) for p in boxes]


@contextmanager
def acting_as(address: str) -> Iterator[Address]:
    """Use ``address`` for the calls inside: kbcore.mail and the channels see it as the caller."""
    _require_owner_sign_in()
    me = parse_address(address)
    with transaction() as conn:
        known = (
            has_mailbox(conn, me)
            and conn.execute(
                "UPDATE mail_boxes SET app_seen_at = now(), app_pushed_at = NULL "
                "WHERE address = %s RETURNING 1",
                (str(me),),
            ).fetchone()
        )
    if not known:
        raise NotFound(f"there is no mailbox {me}. kb_mail_ids lists those there are.")
    with scope.use_principal(scope.Principal(name=f"{me}{VIA_APP}", kind=STAND_IN, role="mail")):
        yield me


def _now() -> datetime:
    return datetime.now(UTC)


def retry_key(address: Address, *what: object) -> str:
    """The id under which a chat's message is stored once. A chat has no id of its own to give,
    and claude.ai may repeat a call whose answer was lost, so the same words to the same place
    within a clock hour count as one. If they went out at the end of the last hour, not longer
    than ten minutes ago, they still do."""

    def key(hour: datetime) -> str:
        same = json.dumps([str(address), *what, hour.strftime("%Y-%m-%dT%H")])
        return f"mcp-{hashlib.sha256(same.encode()).hexdigest()[:40]}"

    now = _now()
    last = key(now - timedelta(hours=1))
    with connect() as conn:
        just_sent = conn.execute(
            """
            SELECT 1 FROM mail_messages WHERE from_address = %(me)s AND client_id = %(key)s
                                          AND created_at > now() - interval '10 minutes'
            UNION ALL
            SELECT 1 FROM mail_posts WHERE from_address = %(me)s AND client_id = %(key)s
                                       AND created_at > now() - interval '10 minutes'
            """,
            {"me": str(address), "key": last},
        ).fetchone()
    return last if just_sent else key(now)
