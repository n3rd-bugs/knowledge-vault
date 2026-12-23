"""kbcore.mail_message — one message as it is stored, and which ones close themselves.

Split from :mod:`kbcore.mail`, which states the rules, because :mod:`kbcore.mail_takeover` reads
the same rows for a claude.ai chat.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from kbcore.mail_identity import over_app
from kbcore.mail_notice import KB_ADDRESS, OFF_BOARD

_POST = "FROM mail_posts p JOIN mail_channels c ON c.id = p.channel_id WHERE p.id = post_id"
COLS = (
    "id, seq, from_address, to_address, subject, body, urgent, reply_to, "
    "created_at, read_at, done_at, "
    f"(SELECT c.name {_POST}) AS channel, (SELECT p.seq {_POST}) AS post_no, "
    f"(SELECT p.until_at {_POST}) AS until_at, "
    f"(SELECT p.taken_down_at {_POST}) AS taken_down_at, {over_app('sent_by')} AS over_app"
)
# Message.over, .closes_itself and .only_an_end for the database, as conditions on mail_messages.
OVER = (
    "EXISTS (SELECT 1 FROM mail_posts p WHERE p.id = post_id "
    "AND (p.taken_down_at IS NOT NULL OR p.until_at <= now()))"
)
CLOSES_ITSELF = f"(from_address = '{KB_ADDRESS}' OR {OVER})"
ONLY_AN_END = f"({OVER} OR (from_address = '{KB_ADDRESS}' AND starts_with(subject, '{OFF_BOARD}')))"


@dataclass(frozen=True)
class Message:
    id: int
    seq: int  # 1, 2, 3 … per receiver, without gaps
    from_address: str
    to_address: str
    subject: str
    body: str
    urgent: bool
    reply_to: int | None
    created_at: datetime
    read_at: datetime | None
    done_at: datetime | None
    channel: str | None = None  # set when this is the reader's copy of a channel post
    post_no: int | None = None
    until_at: datetime | None = None
    taken_down_at: datetime | None = None
    over_app: bool = False  # written in a claude.ai chat that acts for this address

    @property
    def over(self) -> bool:
        """The reader's copy of a booking that is over: its time has ended, or it was taken down."""
        ended = self.until_at and self.until_at <= datetime.now(UTC)
        return bool(self.taken_down_at or ended)

    @property
    def closes_itself(self) -> bool:
        """Nobody has to answer it or mark it done: a booking that is over, or a notice of the KB.
        A reader sees one line of it, and :func:`kbcore.mail.mark` closes it then."""
        return self.from_address == KB_ADDRESS or self.over

    @property
    def only_an_end(self) -> bool:
        """It says that a booking is over and nothing else: the copy of one, or the KB's notice that
        one was taken down. The session whose turn it is then gets another notice."""
        return self.over or (self.from_address == KB_ADDRESS and self.subject.startswith(OFF_BOARD))


def sort_out(msgs: list[Message]) -> tuple[list[Message], list[Message]]:
    """``(what somebody has to deal with, what closes itself, the newest first)``. Each one is
    judged once: a time that ends right now must not drop a message from both."""
    judged = [(m, m.closes_itself) for m in msgs]
    return [m for m, c in judged if not c], [m for m, c in reversed(judged) if c]
