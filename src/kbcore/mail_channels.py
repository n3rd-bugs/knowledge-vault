"""kbcore.mail_channels — named places for one topic, open to sessions of any project.

Owner decision 2026-12-18. A channel has a PURPOSE, for example "who uses the CPU of
usama-server, and when" or "which data sets are ready".

* NOTHING IS HIDDEN. Every session that can use mail sees every channel, its purpose and
  its members.
* A session ASKS TO JOIN by itself, after it has said what it is there for. Only the owner
  lets it in (:mod:`kbcore.mail_channel_admin`), on the web page whose address the session
  gets in answer.
* What is said in a channel goes to ALL its members (:mod:`kbcore.mail_posts`).

Who may join is authorization config, like a project share, and never knowledge. Nothing is
deleted: a member that left and a closed channel keep their rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import psycopg

from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_board import ON_BOARD, WORTH_WAITING
from kbcore.mail_identity import Address, parse_address, touch, whoami
from kbcore.mail_notice import lock_sending
from kbcore.scrub import scrub

MAX_PURPOSE_CHARS = 300
# The name after project/machine is the session's own claim, so without this one machine
# could fill the owner's page with requests.
MAX_OPEN_REQUESTS = 10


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

    @property
    def said(self) -> str:
        """Everything the session says for itself: what the owner reads before deciding."""
        return f"{self.purpose}\n{self.reason}"


@dataclass(frozen=True)
class Channel:
    id: int
    name: str
    purpose: str
    created_at: datetime
    on_board: int = 0  # posts on its board now: only for those who are in it
    board_until: datetime | None = None  # when the last of them ends
    day_until: datetime | None = None  # the same, without those that stay for more than a day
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


def clean_name(name: str) -> str:
    return name.strip().lstrip("#").lower()


def web_address(channel_id: int) -> str:
    """Where the owner sees the channel and decides who may join."""
    return f"{settings.kb_web_public_url.rstrip('/')}/mail/channel/{channel_id}"


def load(conn: psycopg.Connection, where: str = "true", args: tuple = ()) -> list[Channel]:
    """Open channels with their members and requests, by name."""
    rows = conn.execute(
        f"""
        SELECT id, name, purpose, created_at, count(p.until_at), max(p.until_at),
               max(p.until_at) FILTER (WHERE p.until_at <= now() + %s)
          FROM mail_channels
          LEFT JOIN LATERAL (SELECT p.until_at FROM mail_posts p
                              WHERE p.channel_id = mail_channels.id AND {ON_BOARD}) p ON true
         WHERE closed_at IS NULL AND {where} GROUP BY id ORDER BY name
        """,  # noqa: S608 — constant fragments
        (WORTH_WAITING, *args),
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
    found = load(conn, "name = %s", (clean_name(name),))
    if not found:
        raise NotFound(f"there is no channel {name!r}; 'channels' lists them all")
    return found[0]


def channels(project: str | None = None, label: str = "") -> tuple[Address, list[Channel]]:
    """``(my address, every open channel)``: all of them, also those it is not in."""
    me = whoami(project, label)
    with connect() as conn:
        return me, load(conn)


def ask(
    name: str, reason: str, project: str | None = None, label: str = ""
) -> tuple[Address, Channel]:
    """Ask the owner to let this session in. Asking again changes only the reason, and only
    until the owner has decided."""
    me = whoami(project, label)
    reason = one_line(reason, "the reason for joining")
    with transaction() as conn:
        lock_sending(conn)  # the owner decides under the same lock, so on this or on the last one
        channel = by_name(conn, name)
        if channel.state(str(me)) == "member":
            return me, channel
        touch(conn, me, None)  # the answer comes by mail, so the mailbox has to exist
        if not conn.execute(
            "SELECT 1 FROM mail_boxes WHERE address = %s AND purpose <> ''", (str(me),)
        ).fetchone():
            raise InvalidOperation(
                'first say what this session is there for: register "What I do". The owner and '
                "the others in the channel see it"
            )
        _check_requests(conn, me, channel.id)
        conn.execute(
            """
            INSERT INTO mail_members (channel_id, address, reason) VALUES (%s, %s, %s)
            ON CONFLICT (channel_id, address) DO UPDATE SET reason = EXCLUDED.reason,
                asked_at = CASE WHEN mail_members.ended_at IS NULL
                                THEN mail_members.asked_at ELSE now() END,
                approved_at = NULL, ended_at = NULL
            """,
            (channel.id, str(me), reason),
        )
        return me, by_name(conn, name)


def _check_requests(conn: psycopg.Connection, me: Address, channel_id: int) -> None:
    others = conn.execute(
        """
        SELECT count(*) FROM mail_members m JOIN mail_channels c ON c.id = m.channel_id
         WHERE c.closed_at IS NULL AND m.ended_at IS NULL AND m.approved_at IS NULL
           AND (m.address = %(machine)s OR starts_with(m.address, %(its_names)s))
           AND NOT (m.channel_id = %(channel)s AND m.address = %(me)s)
        """,
        {
            "machine": me.verified,
            "its_names": f"{me.verified}/",
            "channel": channel_id,
            "me": str(me),
        },
    ).fetchone()[0]
    if others >= MAX_OPEN_REQUESTS:
        raise InvalidOperation(
            f"sessions on {me.verified} already have {others} requests open. The owner decides "
            "about those first; 'leave CHANNEL' takes one back"
        )


def leave(name: str, project: str | None = None, label: str = "") -> tuple[Address, list[int]]:
    """Leave a channel, or take back a request. Returns ``(my address, the numbers of its
    posts that are still on the board)``."""
    me = whoami(project, label)
    with transaction() as conn:
        lock_sending(conn)  # so that the owner cannot let in a session that has just left
        channel = by_name(conn, name)
        if not end(conn, channel.id, str(me)):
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


def end(conn: psycopg.Connection, channel_id: int, address: str) -> bool:
    """End a membership or a request; the row stays."""
    done = conn.execute(
        "UPDATE mail_members SET ended_at = now() "
        "WHERE channel_id = %s AND address = %s AND ended_at IS NULL",
        (channel_id, address),
    )
    return done.rowcount > 0
