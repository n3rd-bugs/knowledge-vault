"""kbcore.mail_board — posts as they are stored, and which of them are on a channel's board.

THE BOARD shows the posts that were given an end time and have not reached it, for example
"I use the CPU until 18:30Z" or "the new prices are ready, for a week". Posts are numbered
without gaps in each channel, so everyone sees who was first. Who may post, read and take
down is in :mod:`kbcore.mail_posts`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import psycopg

from kbcore.errors import InvalidOperation
from kbcore.mail_identity import APP_MARK, over_app, parse_address

MAX_BOARD_DAYS = 31
ON_BOARD = "p.until_at > now() AND p.taken_down_at IS NULL"

_DURATION_RE = re.compile(r"(\d{1,5})([mhd])")
_CLOCK_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)Z")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


@dataclass(frozen=True)
class Post:
    id: int
    channel_id: int
    channel: str
    channel_closed_at: datetime | None
    no: int  # 1, 2, 3 … in the channel: the lower number was first
    from_address: str
    subject: str
    body: str
    urgent: bool
    created_at: datetime
    until_at: datetime | None
    taken_down_at: datetime | None
    over_app: bool = False  # written in a claude.ai chat that acts for this address

    @property
    def who(self) -> str:
        return parse_address(self.from_address).shown + (APP_MARK if self.over_app else "")

    @property
    def on_board(self) -> bool:
        return bool(self.until_at and not self.taken_down_at and self.until_at > datetime.now(UTC))


def select(conn: psycopg.Connection, where: str, args: tuple) -> list[Post]:
    """Posts by a CONSTANT condition on ``p`` (the post) and ``c`` (its channel)."""
    rows = conn.execute(
        "SELECT p.id, p.channel_id, c.name, c.closed_at, p.seq, p.from_address, p.subject, "
        "p.body, p.urgent, p.created_at, p.until_at, p.taken_down_at, "
        f"{over_app('p.sent_by')} "
        f"FROM mail_posts p JOIN mail_channels c ON c.id = p.channel_id WHERE {where}",  # noqa: S608 — constant fragments
        args,
    ).fetchall()
    return [Post(*r) for r in rows]


def on_the_board(conn: psycopg.Connection, channel_id: int) -> list[Post]:
    """What is on the channel's board now, the first one first."""
    return select(conn, f"p.channel_id = %s AND {ON_BOARD} ORDER BY p.seq", (channel_id,))


def before(conn: psycopg.Connection, mine: Post) -> list[Post]:
    """What is on the board and was there before this post, if it is on the board itself."""
    if not mine.on_board:
        return []
    return [p for p in on_the_board(conn, mine.channel_id) if p.no < mine.no]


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
