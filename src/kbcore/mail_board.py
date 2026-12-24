"""kbcore.mail_board — posts as they are stored, and which of them are on a channel's board.

THE BOARD shows the posts that were given an end time and have not reached it, for example
"I use the CPU until 18:30Z" or "the new prices are ready, for a week". Posts are numbered
without gaps in each channel, so everyone sees who was first. Who may post, read and take
down is in :mod:`kbcore.mail_posts`.

NOTHING RUNS AT THE MOMENT WHEN A TIME ENDS. Whoever looks at the board or posts next is told
(:func:`ended`). The session next in line is told at its next look at its mail, also if the one
before it was taken down (:func:`tell_next`). One that waits with ``kb-mail.sh wait`` looks
every few seconds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import psycopg

from kbcore.errors import InvalidOperation
from kbcore.mail_identity import APP_MARK, Address, over_app, parse_address
from kbcore.mail_notice import KB_ADDRESS, deliver

MAX_BOARD_DAYS = 31
ENDED_HOURS = 24  # how long the board goes on saying that a post's time has ended
MAX_ENDED = 3
# A post that stays for longer than this is an announcement, as a rule. Nobody waits for its end,
# so it does not hold up those behind it.
WORTH_WAITING = timedelta(days=1)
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


def ended(conn: psycopg.Connection, channel_id: int) -> list[Post]:
    """What lately left the board because its time was over, the last one first."""
    return select(
        conn,
        "p.channel_id = %s AND p.taken_down_at IS NULL AND p.until_at <= now() "
        "AND p.until_at > now() - make_interval(hours => %s) ORDER BY p.until_at DESC LIMIT %s",
        (channel_id, ENDED_HOURS, MAX_ENDED),
    )


def next_in_line(now: list[Post]) -> Post | None:
    """Whose turn it is on the board: the first post that does not stay for long."""
    soon = datetime.now(UTC) + WORTH_WAITING
    return next((p for p in now if p.until_at <= soon), None)


def not_counting(before: list[Post]) -> str:
    """Names the posts that stay for long. One of them may be a booking of several days after all,
    and only the reader can judge that."""
    numbers = ", ".join(str(p.no) for p in before)
    return f", not counting what stays longer (post {numbers})" if before else ""


def tell_next(conn: psycopg.Connection, me: Address) -> None:
    """Put an urgent notice into this mailbox if a post of its own is now the first on a board,
    because the last one that it had to wait for has left it. Once for each post, and only while
    it is in the channel. Not if that one was its own too. What a claude.ai chat posted from this
    address is somebody else's: the session waits for it, and is not told when it is its turn.

    Call it before anything else in the transaction: it may take the lock of everything that
    sends."""
    due = conn.execute(
        f"""
        SELECT mine.id, last.id
          FROM mail_posts mine JOIN mail_channels c ON c.id = mine.channel_id
          JOIN mail_members m ON m.channel_id = c.id AND m.address = mine.from_address
                             AND m.approved_at IS NOT NULL AND m.ended_at IS NULL
         CROSS JOIN LATERAL (
               SELECT p.id, p.from_address, p.sent_by, LEAST(p.until_at, p.taken_down_at) AS left_at
                 FROM mail_posts p
                WHERE p.channel_id = mine.channel_id AND p.seq < mine.seq
                  AND p.until_at <= mine.created_at + %(long)s
                  AND LEAST(p.until_at, p.taken_down_at) > mine.created_at
                ORDER BY left_at DESC, p.seq DESC LIMIT 1) last
         WHERE mine.from_address = %(me)s AND NOT {over_app("mine.sent_by")}
           AND mine.until_at > now() AND mine.taken_down_at IS NULL AND c.closed_at IS NULL
           AND mine.created_at > now() - make_interval(days => %(days)s)
           AND last.left_at <= now()
           AND (last.from_address <> %(me)s OR {over_app("last.sent_by")})
           AND NOT EXISTS (SELECT 1 FROM mail_messages WHERE from_address = %(kb)s
                                                         AND client_id = 'first-' || mine.id)
        """,  # noqa: S608 — constant fragment
        {"me": str(me), "long": WORTH_WAITING, "days": MAX_BOARD_DAYS, "kb": KB_ADDRESS},
    ).fetchall()
    for mine_id, last_id in due:
        (mine,), (last,) = (select(conn, "p.id = %s", (i,)) for i in (mine_id, last_id))
        that = f"post {last.no} from {last.who}"
        why = f"{that} was taken down"
        if not last.taken_down_at:  # the warning stands in the subject: nobody is shown more
            why = f"the time of {that} is over, but the KB cannot tell whether its work is finished"
        deliver(
            conn,
            str(me),
            f"Your post {mine.no} is now the first on the board of {mine.channel}"
            f"{not_counting(before(conn, mine))}: {why}",
            f"Post {last.no} from {last.who} was to stay there until "
            f"{last.until_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC. "
            f"'board {mine.channel}' shows what is on the board now.",
            urgent=True,  # so that a `wait --hold` ends too: the time of its own post is running
            once=f"first-{mine.id}",
        )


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
