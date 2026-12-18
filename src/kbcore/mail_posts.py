"""kbcore.mail_posts — what is said in a channel, and the channel's board.

* A POST GOES TO EVERYONE in the channel. Each member gets its own copy in its mailbox, so
  waiting, reading and "done" work as they do for a direct message.
* THE BOARD shows the posts that were given an end time and have not reached it, for
  example "I use the CPU until 18:30Z" or "the new prices are ready, for a week". Posts are
  numbered without gaps in each channel, so everyone sees who was first. The sender, or the
  owner, can take a post down earlier, and then everyone gets a notice.

Only members can post and read; see :mod:`kbcore.mail_channels`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import psycopg

from kbcore import mail, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_channels import Channel, by_name
from kbcore.mail_identity import Address, has_mailbox, parse_address, touch, whoami
from kbcore.mail_notice import deliver, lock_sending

MAX_BOARD_DAYS = 31
OWNER_RECENT = 20

_DURATION_RE = re.compile(r"(\d{1,5})([mhd])")
_CLOCK_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)Z")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}
_COLS = (
    "p.id, p.channel_id, c.name, p.seq, p.from_address, p.subject, p.body, p.urgent, "
    "p.created_at, p.until_at, p.taken_down_at"
)
_FROM = "FROM mail_posts p JOIN mail_channels c ON c.id = p.channel_id"
_ON_BOARD = "p.until_at > now() AND p.taken_down_at IS NULL"


@dataclass(frozen=True)
class Post:
    id: int
    channel_id: int
    channel: str
    no: int  # 1, 2, 3 … in the channel: the lower number was first
    from_address: str
    subject: str
    body: str
    urgent: bool
    created_at: datetime
    until_at: datetime | None
    taken_down_at: datetime | None

    @property
    def who(self) -> str:
        return parse_address(self.from_address).shown


def parse_until(text: str, now: datetime | None = None) -> datetime:
    """``90m``, ``8h``, ``2d``, or a UTC time of day such as ``18:30Z`` (the next one)."""
    now = now or datetime.now(UTC)
    text = text.strip()
    if m := _DURATION_RE.fullmatch(text):
        until = now + timedelta(**{_UNITS[m[2]]: int(m[1])})
    elif m := _CLOCK_RE.fullmatch(text):
        until = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        until += timedelta(days=until <= now)
    else:
        raise InvalidOperation("give the end as 90m, 8h or 2d, or as a UTC time such as 18:30Z")
    if not now < until <= now + timedelta(days=MAX_BOARD_DAYS):
        raise InvalidOperation(f"a post can stay on the board for up to {MAX_BOARD_DAYS} days")
    return until


def _member_channel(conn: psycopg.Connection, me: Address, name: str) -> Channel:
    channel = by_name(conn, name)
    if channel.state(str(me)) != "member":
        raise InvalidOperation(
            f"{me} is not in the channel {channel.name}. Ask to join it with "
            f"'join {channel.name} \"why\"'; the owner decides."
        )
    return channel


def _check_limit(conn: psycopg.Connection, me: Address, urgent: bool) -> None:
    """A post wakes everyone, so an address has fewer of them than of direct messages."""
    limit = settings.kb_mail_channel_hourly_limit if settings.kb_mail_hourly_limit > 0 else 0
    if limit <= 0:
        raise mail.MailLimit("posting in channels is switched off on this server")
    used = conn.execute(
        "SELECT count(*) FROM mail_posts WHERE from_address = %s AND urgent = %s "
        "AND created_at > now() - interval '1 hour'",
        (str(me), urgent),
    ).fetchone()[0]
    if used >= limit:
        kind = "urgent posts" if urgent else "posts"
        raise mail.MailLimit(f"not posted: {me} has used its {limit} {kind} for this hour")


def _board(conn: psycopg.Connection, channel_id: int) -> list[Post]:
    rows = conn.execute(
        f"SELECT {_COLS} {_FROM} WHERE p.channel_id = %s AND {_ON_BOARD} ORDER BY p.seq",  # noqa: S608 — constant fragments
        (channel_id,),
    ).fetchall()
    return [Post(*r) for r in rows]


def post(
    channel_name: str,
    subject: str,
    body: str,
    client_id: str,
    *,
    project: str | None = None,
    label: str = "",
    urgent: bool = False,
    until: str = "",
    reply_to: int | None = None,
) -> tuple[Post, bool, int, list[Post]]:
    """Tell everyone in a channel. Returns ``(post, already_posted, receivers, earlier)``.

    ``until`` puts it on the board; ``earlier`` is then what was on the board before it, also
    when a retry is answered, because the first answer may never have arrived.
    ``reply_to`` is the id of the post that this one answers.
    """
    me = whoami(project, label)
    if not mail.CLIENT_ID_RE.fullmatch(client_id):
        raise InvalidOperation("a message id is 8 to 100 letters, digits or . _ : / -")
    subject = mail.check_text(subject, body)
    until_at = parse_until(until) if until else None
    with transaction() as conn:
        lock_sending(conn)
        channel = _member_channel(conn, me, channel_name)
        prior = conn.execute(
            f"SELECT {_COLS} {_FROM} WHERE p.from_address = %s AND p.client_id = %s",  # noqa: S608 — constant fragments
            (str(me), client_id),
        ).fetchone()
        if prior is not None:
            old = Post(*prior)
            if (old.channel, old.subject, old.body, old.urgent) != (
                channel.name,
                subject,
                body,
                urgent,
            ):
                raise InvalidOperation("that message id was already used for a different message")
            return old, True, 0, _before(conn, old)
        if reply_to and _one(conn, reply_to).channel_id != channel.id:
            raise InvalidOperation("the channel of that message is closed")
        _check_limit(conn, me, urgent)
        touch(conn, me, None)
        row = conn.execute(
            """
            INSERT INTO mail_posts (channel_id, seq, client_id, from_address, sent_by, subject,
                                    body, urgent, reply_to, until_at)
            VALUES (%s, (SELECT COALESCE(max(seq), 0) + 1 FROM mail_posts WHERE channel_id = %s),
                    %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                channel.id,
                channel.id,
                client_id,
                str(me),
                scope.current().name,
                subject,
                body,
                urgent,
                reply_to,
                until_at,
            ),
        ).fetchone()
        receivers = [
            m.address
            for m in channel.members
            if m.address != str(me) and has_mailbox(conn, parse_address(m.address))
        ]
        copy = {"sender": str(me), "sent_by": scope.current().name, "urgent": urgent}
        for address in receivers:
            deliver(conn, address, subject, body, post_id=row[0], **copy)
        new = _one(conn, row[0])
        return new, False, len(receivers), _before(conn, new)


def _before(conn: psycopg.Connection, mine: Post) -> list[Post]:
    """What is on the board and was there before this post, if it is on the board itself."""
    return [p for p in _board(conn, mine.channel_id) if p.no < mine.no] if mine.until_at else []


def _one(conn: psycopg.Connection, post_id: int) -> Post:
    row = conn.execute(f"SELECT {_COLS} {_FROM} WHERE p.id = %s", (post_id,)).fetchone()  # noqa: S608 — constant fragments
    if row is None:
        raise NotFound("there is no such post")
    return Post(*row)


def post_behind(
    message_id: int, project: str | None = None, label: str = ""
) -> tuple[str, int] | None:
    """``(channel, post id)`` if this message in the caller's mailbox came from a channel."""
    me = whoami(project, label)
    with connect() as conn:
        return conn.execute(
            "SELECT c.name, p.id FROM mail_messages m JOIN mail_posts p ON p.id = m.post_id "
            "JOIN mail_channels c ON c.id = p.channel_id WHERE m.id = %s AND m.to_address = %s",
            (message_id, str(me)),
        ).fetchone()


def board(
    channel_name: str, project: str | None = None, label: str = ""
) -> tuple[Channel, list[Post]]:
    """What is on the channel's board now, the first one first (members only)."""
    me = whoami(project, label)
    with connect() as conn:
        channel = _member_channel(conn, me, channel_name)
        return channel, _board(conn, channel.id)


def read_post(
    channel_name: str, no: int, project: str | None = None, label: str = ""
) -> tuple[Post, list[tuple[str, datetime | None]]]:
    """One post by its number in the channel (members only), also one from before it joined,
    and ``(address, when it read the post)`` for everyone it was sent to."""
    me = whoami(project, label)
    with connect() as conn:
        channel = _member_channel(conn, me, channel_name)
        row = conn.execute(
            f"SELECT {_COLS} {_FROM} WHERE p.channel_id = %s AND p.seq = %s",  # noqa: S608 — constant fragments
            (channel.id, no),
        ).fetchone()
        if row is None:
            raise NotFound(f"there is no post {no} in {channel.name}")
        readers = conn.execute(
            "SELECT to_address, read_at FROM mail_messages WHERE post_id = %s ORDER BY to_address",
            (row[0],),
        ).fetchall()
    return Post(*row), readers


def posts_for_owner(channel_id: int) -> tuple[list[Post], list[Post]]:
    """``(what is on the board, the newest of the other posts, newest first)``."""
    scope.require_owner("reading a channel")
    with connect() as conn:
        rows = conn.execute(
            f"SELECT {_COLS} {_FROM} WHERE p.channel_id = %s AND ({_ON_BOARD}) IS NOT TRUE "  # noqa: S608 — constant fragments
            "ORDER BY p.seq DESC LIMIT %s",
            (channel_id, OWNER_RECENT),
        ).fetchall()
        return _board(conn, channel_id), [Post(*r) for r in rows]


def take_down(channel_name: str, no: int, project: str | None = None, label: str = "") -> Post:
    """Take one's OWN post off the board and tell the others. Doing it twice is harmless, and
    a session that has left the channel can still do it."""
    me = whoami(project, label)
    with transaction() as conn:
        lock_sending(conn)
        channel = by_name(conn, channel_name)
        row = conn.execute(
            "SELECT id FROM mail_posts WHERE channel_id = %s AND seq = %s AND from_address = %s",
            (channel.id, no, str(me)),
        ).fetchone()
        if row is None:  # somebody else's post gets the same answer as none
            raise NotFound(f"{me} has no post {no} in {channel.name}; only its sender can do this")
        return _take_down(conn, channel, row[0], str(me))


def take_down_for_owner(channel_id: int, no: int) -> Post:
    scope.require_owner("taking a post down")
    with transaction() as conn:
        lock_sending(conn)
        row = conn.execute(
            f"SELECT c.name, p.id {_FROM} "  # noqa: S608 — constant fragments
            "WHERE p.channel_id = %s AND p.seq = %s AND c.closed_at IS NULL",
            (channel_id, no),
        ).fetchone()
        if row is None:
            raise NotFound(f"there is no post {no} in this channel")
        return _take_down(conn, by_name(conn, row[0]), row[1], "the owner")


def _take_down(conn: psycopg.Connection, channel: Channel, post_id: int, who: str) -> Post:
    changed = conn.execute(
        f"UPDATE mail_posts p SET taken_down_at = now() WHERE id = %s AND {_ON_BOARD}",  # noqa: S608 — constant fragment
        (post_id,),
    ).rowcount
    found = _one(conn, post_id)
    if changed:
        subject = f"Off the board of {channel.name}: no. {found.no}, {found.subject}"
        for member in channel.members:
            if member.address != who and has_mailbox(conn, parse_address(member.address)):
                deliver(conn, member.address, subject[:200], f"{who} took it down.")
    return found
