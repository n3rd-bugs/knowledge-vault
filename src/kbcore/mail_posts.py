"""kbcore.mail_posts — what is said in a channel.

* A POST GOES TO EVERYONE in the channel. Each member gets its own copy in its mailbox, so
  waiting, reading and "done" work as they do for a direct message. A member whose token is
  not valid at that moment gets its copy too, and reads it when it is back. The sender gets
  none, but if a claude.ai chat posts for a session, that session has to hear it as well.
* With an end time, a post is also on the channel's BOARD (:mod:`kbcore.mail_board`). Its
  sender, or the owner, can take it down earlier, and then everyone gets a notice.

Only members can post and read; see :mod:`kbcore.mail_channels`.
"""

from __future__ import annotations

from datetime import datetime

import psycopg

from kbcore import mail, mail_push, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_board import ON_BOARD, Post, before, ended, on_the_board, parse_until, select
from kbcore.mail_channels import Channel, by_name, clean_name, load
from kbcore.mail_identity import STAND_IN, Address, touch, whoami
from kbcore.mail_notice import OFF_BOARD, deliver, lock_sending

OWNER_RECENT = 20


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
    when a retry is answered, because the first answer may never have arrived (but only to a
    session that is still in the channel).
    ``reply_to`` is the id of the post that this one answers.
    """
    me = whoami(project, label)
    if not mail.CLIENT_ID_RE.fullmatch(client_id):
        raise InvalidOperation("a message id is 8 to 100 letters, digits or . _ : / -")
    subject = mail.check_text(subject, body)
    until_at = parse_until(until) if until else None
    with transaction() as conn:
        lock_sending(conn)
        # Before anything that can refuse: a session that was removed after its first attempt
        # must still learn that the post was stored.
        prior = select(conn, "p.from_address = %s AND p.client_id = %s", (str(me), client_id))
        if prior:
            old = prior[0]
            same = (old.channel, old.subject, old.body, old.urgent)
            if same != (clean_name(channel_name), subject, body, urgent):
                raise InvalidOperation("that message id was already used for a different message")
            if old.channel_closed_at:
                raise InvalidOperation(
                    f"nothing sent now: with this id, post {old.no} went to a channel "
                    f"{old.channel} that has been closed since"
                )
            inside = by_name(conn, channel_name).state(str(me)) == "member"
            return old, True, 0, before(conn, old) if inside else []
        channel = _member_channel(conn, me, channel_name)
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
        receivers = [m.address for m in channel.members if m.address != str(me)]
        copy = {"sender": str(me), "sent_by": scope.current().name, "urgent": urgent}
        own = [str(me)] if scope.current().kind == STAND_IN else []
        for address in receivers + own:
            deliver(conn, address, subject, body, post_id=row[0], **copy)
        new = _one(conn, row[0])
        answer = new, False, len(receivers), before(conn, new)
        tell = mail_push.due(conn, receivers, urgent)  # not `own`: the phone wrote that itself
    mail_push.push(tell, urgent)
    return answer


def _one(conn: psycopg.Connection, post_id: int) -> Post:
    found = select(conn, "p.id = %s", (post_id,))
    if not found:
        raise NotFound("there is no such post")
    return found[0]


def post_behind(message_id: int, project: str | None = None, label: str = "") -> Post | None:
    """The post, if this message in the caller's mailbox is its copy of one."""
    me = whoami(project, label)
    with connect() as conn:
        mine = "p.id = (SELECT post_id FROM mail_messages WHERE id = %s AND to_address = %s)"
        found = select(conn, mine, (message_id, str(me)))
    return found[0] if found else None


def board(
    channel_name: str, project: str | None = None, label: str = ""
) -> tuple[Channel, list[Post]]:
    """What is on the channel's board now, the first one first (members only)."""
    me = whoami(project, label)
    with connect() as conn:
        channel = _member_channel(conn, me, channel_name)
        return channel, on_the_board(conn, channel.id)


def turn(
    channel_name: str, project: str | None = None, label: str = ""
) -> tuple[list[Post], list[Post]]:
    """``(posts whose time ended lately, what is on the board now)``. Nobody is told at the
    moment when a time ends, so whoever looks at the board or posts next is. Empty, and never an
    error, outside the channel: the post before this call is stored, whatever has happened since."""
    me = whoami(project, label)
    with connect() as conn:
        for channel in load(conn, "name = %s", (clean_name(channel_name),)):
            if channel.state(str(me)) == "member":
                return ended(conn, channel.id), on_the_board(conn, channel.id)
    return [], []


def read_post(
    channel_name: str, no: int, project: str | None = None, label: str = ""
) -> tuple[Post, list[tuple[str, datetime | None]]]:
    """One post by its number in the channel (members only), also one from before it joined,
    and ``(address, when it read the post)`` for everyone it was sent to."""
    me = whoami(project, label)
    with connect() as conn:
        channel = _member_channel(conn, me, channel_name)
        found = select(conn, "p.channel_id = %s AND p.seq = %s", (channel.id, no))
        if not found:
            raise NotFound(f"there is no post {no} in {channel.name}")
        readers = conn.execute(
            "SELECT to_address, read_at FROM mail_messages WHERE post_id = %s ORDER BY to_address",
            (found[0].id,),
        ).fetchall()
    return found[0], readers


def posts_for_owner(channel_id: int) -> tuple[list[Post], list[Post]]:
    """``(what is on the board, the newest of the other posts, newest first)``."""
    scope.require_owner("reading a channel")
    with connect() as conn:
        others = f"p.channel_id = %s AND ({ON_BOARD}) IS NOT TRUE ORDER BY p.seq DESC LIMIT %s"
        return on_the_board(conn, channel_id), select(conn, others, (channel_id, OWNER_RECENT))


def take_down(channel_name: str, no: int, project: str | None = None, label: str = "") -> Post:
    """Take one's OWN post off the board and tell the others. Doing it twice is harmless, and
    a session that has left the channel can still do it."""
    me = whoami(project, label)
    with transaction() as conn:
        lock_sending(conn)
        channel = by_name(conn, channel_name)
        mine = "p.channel_id = %s AND p.seq = %s AND p.from_address = %s"
        found = select(conn, mine, (channel.id, no, str(me)))
        if not found:  # somebody else's post gets the same answer as none
            raise NotFound(f"{me} has no post {no} in {channel.name}; only its sender can do this")
        return _take_down(conn, channel, found[0], by_owner=False)


def take_down_for_owner(channel_id: int, no: int) -> Post:
    scope.require_owner("taking a post down")
    with transaction() as conn:
        lock_sending(conn)
        here = "p.channel_id = %s AND p.seq = %s AND c.closed_at IS NULL"
        found = select(conn, here, (channel_id, no))
        if not found:
            raise NotFound(f"there is no post {no} in this channel")
        return _take_down(conn, by_name(conn, found[0].channel), found[0], by_owner=True)


def _take_down(conn: psycopg.Connection, channel: Channel, post: Post, *, by_owner: bool) -> Post:
    changed = conn.execute(
        f"UPDATE mail_posts p SET taken_down_at = now() WHERE id = %s AND {ON_BOARD}",  # noqa: S608 — constant fragment
        (post.id,),
    ).rowcount
    if changed:
        # The notice comes from the KB, so a session's own words never go into its subject. In the
        # text they come last, on a line of their own: nothing in them can end the quotation.
        subject = f"{OFF_BOARD} {channel.name}: post {post.no} from {post.who}"
        who = "The owner" if by_owner else "Its sender"
        body = f"{who} took it down. Its subject, in the words of its sender:\n> {post.subject}"
        for address in sorted({m.address for m in channel.members} - {post.from_address}):
            deliver(conn, address, subject[: mail.MAX_SUBJECT_CHARS], body)
        if by_owner:  # its sender has to stop, and must see who says so; also if it has left
            subject = f"The owner took your post {post.no} off the board of {channel.name}"
            deliver(conn, post.from_address, subject, body)
    return _one(conn, post.id)
