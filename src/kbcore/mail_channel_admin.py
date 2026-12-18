"""kbcore.mail_channel_admin — what only the owner does with channels (:mod:`kbcore.mail_channels`):
create and close them, say what they are for, and let sessions in.

Each session concerned gets a notice in its mailbox. A notice is delivered even if the
session's token is not valid at that moment, so it is there when the session comes back.
"""

from __future__ import annotations

import re

import psycopg

from kbcore import scope
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_channels import Channel, clean_name, end, load, one_line
from kbcore.mail_notice import deliver, lock_sending

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,40}")
_OWNER_WHAT = "deciding about channels"


def overview() -> list[Channel]:
    """Every open channel with its members and the sessions that ask to join."""
    scope.require_owner(_OWNER_WHAT)
    with connect() as conn:
        return load(conn)


def get_channel(channel_id: int) -> Channel:
    scope.require_owner(_OWNER_WHAT)
    with connect() as conn:
        return _by_id(conn, channel_id)


def _by_id(conn: psycopg.Connection, channel_id: int) -> Channel:
    found = load(conn, "id = %s", (channel_id,))
    if not found:
        raise NotFound(f"channel {channel_id} does not exist")
    return found[0]


def create_channel(name: str, purpose: str) -> int:
    scope.require_owner(_OWNER_WHAT)
    name = clean_name(name)
    if not _NAME_RE.fullmatch(name):
        raise InvalidOperation(
            "a channel name is 2-41 small letters, digits or dashes, starting with a letter "
            "or digit"
        )
    purpose = one_line(purpose, "a purpose")
    with transaction() as conn:
        row = conn.execute(
            "INSERT INTO mail_channels (name, purpose) VALUES (%s, %s) "
            "ON CONFLICT (name) WHERE closed_at IS NULL DO NOTHING RETURNING id",
            (name, purpose),
        ).fetchone()
    if row is None:
        raise InvalidOperation(f"there is already a channel named {name!r}")
    return int(row[0])


def set_purpose(channel_id: int, purpose: str) -> None:
    scope.require_owner(_OWNER_WHAT)
    purpose = one_line(purpose, "a purpose")
    with transaction() as conn:
        channel = _by_id(conn, channel_id)
        conn.execute("UPDATE mail_channels SET purpose = %s WHERE id = %s", (purpose, channel.id))


def close_channel(channel_id: int) -> None:
    """Close a channel. Its members are told, and so is every session that still waits for an
    answer. What was said in it stays stored."""
    scope.require_owner(_OWNER_WHAT)
    with transaction() as conn:
        lock_sending(conn)  # taken first, as in every function that sends
        channel = _by_id(conn, channel_id)
        conn.execute("UPDATE mail_channels SET closed_at = now() WHERE id = %s", (channel.id,))
        for someone in (*channel.members, *channel.asking):
            _tell(conn, someone.address, f"The channel {channel.name} was closed by the owner")


def decide(channel_id: int, address: str, *, admit: bool, shown: str | None = None) -> None:
    """Let a session in, or refuse or remove it. It gets a notice in its mailbox.

    ``shown`` is what the owner read about the session (:attr:`mail_channels.Member.said`).
    If the session has said something else since then, nothing is decided.
    """
    scope.require_owner(_OWNER_WHAT)
    with transaction() as conn:
        lock_sending(conn)
        channel = _by_id(conn, channel_id)
        state = channel.state(address)
        if not state:
            raise NotFound(f"{address} is not in the channel {channel.name} and does not ask to be")
        if not admit:
            end(conn, channel.id, address)
            what = "removed you from" if state == "member" else "did not let you into"
            _tell(conn, address, f"The owner {what} the channel {channel.name}")
        elif state == "asked":
            (asking,) = (m for m in channel.asking if m.address == address)
            if shown is not None and shown.replace("\r\n", "\n") != asking.said:
                raise InvalidOperation(
                    f"{asking.who} has changed what it says about itself. Read it again below"
                )
            conn.execute(
                "UPDATE mail_members SET approved_at = now() "
                "WHERE channel_id = %s AND address = %s AND ended_at IS NULL",
                (channel.id, address),
            )
            _tell(
                conn,
                address,
                f"You are now in the channel {channel.name}",
                f"Purpose: {channel.purpose}\n'board {channel.name}' shows what is on its board.",
            )


def _tell(conn: psycopg.Connection, address: str, subject: str, body: str = "") -> None:
    deliver(conn, address, subject, body or subject)
