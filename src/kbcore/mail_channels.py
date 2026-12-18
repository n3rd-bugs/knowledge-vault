"""kbcore.mail_channels — named places for one topic, open to sessions of any project.

Owner decision 2026-12-18. A channel has a PURPOSE, for example "who uses the CPU of
usama-server, and when" or "which data sets are ready".

* NOTHING IS HIDDEN. Every session that can use mail sees every channel, its purpose and
  its members.
* A session ASKS TO JOIN by itself, after it has said what it is there for. Only the owner
  lets it in, on the web page whose address the session gets in answer.
* What is said in a channel goes to ALL its members (:mod:`kbcore.mail_posts`).

Who may join is authorization config, like a project share, and never knowledge. Nothing is
deleted: a member that left and a closed channel keep their rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

import psycopg

from kbcore import scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_identity import Address, has_mailbox, parse_address, touch, whoami
from kbcore.mail_notice import deliver, lock_sending
from kbcore.scrub import scrub

MAX_PURPOSE_CHARS = 300
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,40}")
_OWNER_WHAT = "deciding about channels"


@dataclass(frozen=True)
class Member:
    address: str
    reason: str
    asked_at: datetime
    approved_at: datetime | None
    purpose: str  # what the session says it is there for
    last_seen_at: datetime | None

    @property
    def who(self) -> str:
        return parse_address(self.address).shown


@dataclass(frozen=True)
class Channel:
    id: int
    name: str
    purpose: str
    created_at: datetime
    members: tuple[Member, ...] = field(default_factory=tuple)
    asking: tuple[Member, ...] = field(default_factory=tuple)

    def state(self, address: str) -> str:
        """``member``, ``asked`` or an empty string."""
        if any(m.address == address for m in self.members):
            return "member"
        return "asked" if any(m.address == address for m in self.asking) else ""


def one_line(text: str, what: str) -> str:
    """Text shown to other sessions and to the owner: one line, no credential in it."""
    text = " ".join(text.split())
    if not text or len(text) > MAX_PURPOSE_CHARS:
        raise InvalidOperation(f"{what} is 1 to {MAX_PURPOSE_CHARS} characters, on one line")
    if scrub(text)[1]:
        raise InvalidOperation(f"{what} contains something that must not be stored")
    return text


def web_address(channel_id: int) -> str:
    """Where the owner sees the channel and decides who may join."""
    return f"{settings.kb_web_public_url.rstrip('/')}/mail/channel/{channel_id}"


def _load(conn: psycopg.Connection, where: str = "true", args: tuple = ()) -> list[Channel]:
    """Open channels with their members and requests, by name."""
    rows = conn.execute(
        "SELECT id, name, purpose, created_at FROM mail_channels "
        f"WHERE closed_at IS NULL AND {where} ORDER BY name",  # noqa: S608 — constant fragments
        args,
    ).fetchall()
    people = conn.execute(
        """
        SELECT m.channel_id, m.address, m.reason, m.asked_at, m.approved_at,
               COALESCE(b.purpose, ''), b.last_seen_at
          FROM mail_members m LEFT JOIN mail_boxes b ON b.address = m.address
         WHERE m.ended_at IS NULL AND m.channel_id = ANY(%s) ORDER BY m.address
        """,
        ([r[0] for r in rows],),
    ).fetchall()
    out = []
    for row in rows:
        mine = [Member(*p[1:]) for p in people if p[0] == row[0]]
        out.append(
            Channel(
                *row,
                members=tuple(m for m in mine if m.approved_at),
                asking=tuple(m for m in mine if not m.approved_at),
            )
        )
    return out


def by_name(conn: psycopg.Connection, name: str) -> Channel:
    found = _load(conn, "name = %s", (name.strip().lstrip("#").lower(),))
    if not found:
        raise NotFound(f"there is no channel {name!r}; 'channels' lists them all")
    return found[0]


# ---------------------------------------------------------------- for sessions


def channels(project: str | None = None, label: str = "") -> tuple[Address, list[Channel]]:
    """``(my address, every open channel)``: all of them, also those it is not in."""
    me = whoami(project, label)
    with connect() as conn:
        return me, _load(conn)


def ask(
    name: str, reason: str, project: str | None = None, label: str = ""
) -> tuple[Address, Channel]:
    """Ask the owner to let this session in. Asking again changes only the reason."""
    me = whoami(project, label)
    reason = one_line(reason, "the reason for joining")
    with transaction() as conn:
        channel = by_name(conn, name)
        touch(conn, me, None)  # the answer comes by mail, so the mailbox has to exist
        if not conn.execute(
            "SELECT 1 FROM mail_boxes WHERE address = %s AND purpose <> ''", (str(me),)
        ).fetchone():
            raise InvalidOperation(
                'first say what this session is there for: register "What I do". The owner and '
                "the others in the channel see it"
            )
        conn.execute(
            """
            INSERT INTO mail_members (channel_id, address, reason) VALUES (%s, %s, %s)
            ON CONFLICT (channel_id, address) DO UPDATE SET reason = EXCLUDED.reason,
                asked_at = CASE WHEN mail_members.ended_at IS NULL
                                THEN mail_members.asked_at ELSE now() END,
                approved_at = CASE WHEN mail_members.ended_at IS NULL
                                   THEN mail_members.approved_at END,
                ended_at = NULL
            """,
            (channel.id, str(me), reason),
        )
        return me, by_name(conn, name)


def leave(name: str, project: str | None = None, label: str = "") -> tuple[Address, list[int]]:
    """Leave a channel, or take back a request. Returns ``(my address, the numbers of its
    posts that are still on the board)``."""
    me = whoami(project, label)
    with transaction() as conn:
        channel = by_name(conn, name)
        if not _end(conn, channel.id, str(me)):
            raise NotFound(f"{me} is not in the channel {channel.name}")
        rows = conn.execute(
            "SELECT seq FROM mail_posts WHERE channel_id = %s AND from_address = %s "
            "AND until_at > now() AND taken_down_at IS NULL ORDER BY seq",
            (channel.id, str(me)),
        ).fetchall()
    return me, [r[0] for r in rows]


def register(purpose: str, project: str | None = None, label: str = "") -> Address:
    """Say what this session is there for."""
    me = whoami(project, label)
    purpose = one_line(purpose, "a purpose")
    with transaction() as conn:
        touch(conn, me, None)
        conn.execute("UPDATE mail_boxes SET purpose = %s WHERE address = %s", (purpose, str(me)))
    return me


def _end(conn: psycopg.Connection, channel_id: int, address: str) -> bool:
    done = conn.execute(
        "UPDATE mail_members SET ended_at = now() "
        "WHERE channel_id = %s AND address = %s AND ended_at IS NULL",
        (channel_id, address),
    )
    return done.rowcount > 0


# ---------------------------------------------------------------- for the owner


def overview() -> list[Channel]:
    """Every open channel with its members and the sessions that ask to join (owner)."""
    scope.require_owner(_OWNER_WHAT)
    with connect() as conn:
        return _load(conn)


def get_channel(channel_id: int) -> Channel:
    scope.require_owner(_OWNER_WHAT)
    with connect() as conn:
        return _by_id(conn, channel_id)


def _by_id(conn: psycopg.Connection, channel_id: int) -> Channel:
    found = _load(conn, "id = %s", (channel_id,))
    if not found:
        raise NotFound(f"channel {channel_id} does not exist")
    return found[0]


def create_channel(name: str, purpose: str) -> int:
    scope.require_owner(_OWNER_WHAT)
    name = name.strip().lstrip("#").lower()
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
    """Close a channel and tell its members. What was said in it stays stored."""
    scope.require_owner(_OWNER_WHAT)
    with transaction() as conn:
        lock_sending(conn)  # taken first, as in every function that sends
        channel = _by_id(conn, channel_id)
        conn.execute("UPDATE mail_channels SET closed_at = now() WHERE id = %s", (channel.id,))
        for member in channel.members:
            _tell(conn, member.address, f"The channel {channel.name} was closed by the owner")


def decide(channel_id: int, address: str, *, admit: bool) -> None:
    """Let a session in, or refuse or remove it. It gets a notice in its mailbox."""
    scope.require_owner(_OWNER_WHAT)
    with transaction() as conn:
        lock_sending(conn)
        channel = _by_id(conn, channel_id)
        state = channel.state(address)
        if not state:
            raise NotFound(f"{address} is not in the channel {channel.name} and does not ask to be")
        if not admit:
            _end(conn, channel.id, address)
            what = "removed you from" if state == "member" else "did not let you into"
            _tell(conn, address, f"The owner {what} the channel {channel.name}")
        elif state == "asked":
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
    if has_mailbox(conn, parse_address(address)):
        deliver(conn, address, subject, body or subject)
