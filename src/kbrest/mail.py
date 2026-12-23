"""kbrest.mail — the session-mail endpoints and the plain text they return.

Made for one client: ``kb-mail.sh``, which comes with the KB hooks and needs only bash and
curl. So requests are plain form fields and every answer is text a session can read as it is.
Channels have their own endpoints in kbrest.mail_channels, and what a session is told when it
starts is in kbrest.mail_note.

WHAT IS SHOWN IS WHAT IS MARKED READ. Claude Code cuts long command output, so one answer
stays near DISPLAY_BYTES, and its line ``@mail ids=…``, which the script does not print,
names only the messages it contains. One message that is too long by itself is cut, and
says so. Urgent messages are named in the first line whether or not they fit.

A message that closes itself (a booking that is over, a notice of the KB) is shown as one line.
Its text is not shown, so it does not count as read: the same ``ids`` close it (kbcore.mail.mark).

How a message looks is in kbcore.mail_text; all rules are in kbcore.mail.
"""

from __future__ import annotations

import base64
from datetime import UTC

from fastapi import Form
from fastapi.responses import PlainTextResponse

from kbcore import mail, mail_identity, mail_posts, setup_manifest
from kbcore.config import settings
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_message import sort_out
from kbcore.mail_text import (
    DISPLAY_BYTES,
    MAX_LINES,
    NOTICE,
    brief,
    fit,
    listed,
    older,
    one_line,
    peer_line,
    posted,
    presence,
    render,
    size,
    stamp,
)
from kbrest.mail_http import b64, guarded, new_router

CLIENT = setup_manifest.SETUP_ASSETS / "kb-mail.sh"
HOW_TO_ANSWER = 'To answer one: reply ID -m "Text". Nothing left to do for it: done ID.'
NO_PURPOSE = (
    'This session has not said what it is there for. Do it once: register "What I do". '
    "The others see it."
)

router = new_router()


@router.get("/client.sh")
def client_script() -> PlainTextResponse:
    """The script alone, for a machine whose KB hooks cannot be updated at the moment."""
    return PlainTextResponse(CLIENT.read_text(encoding="utf-8"))


def elsewhere(project: str, label: str, most: int = MAX_LINES) -> list[str]:
    boxes = [
        f"{address} ({count}{', URGENT' if urgent else ''})"
        for address, count, urgent in mail.unread_elsewhere(project, label)
    ]
    if not boxes:
        return []
    more = f" and {len(boxes) - most} more" if len(boxes) > most else ""
    return [
        f"Unread mail at other addresses of this machine: {', '.join(boxes[:most])}{more}. "
        "If one of them is yours, say so on every command: --as NAME, or --as - for the one "
        "without a name."
    ]


@router.get("/unread")
def api_unread(project: str = "", label: str = "", hold: int = 0) -> PlainTextResponse:
    """For a session that waits: one line for each unread message, ``@mail none`` when there
    is none. Marks nothing read. ``hold`` is how long the session holds ordinary mail; -1 says
    that it has stopped waiting, and is answered with the address that nobody waits at now."""

    def run() -> str:
        me, msgs = mail.inbox(project, label, only_unread=True, hold_seconds=hold)
        if hold < 0:
            ended = f"{me} is not waiting for mail any more."
            return "\n".join([ended, *elsewhere(project, label)])
        if not msgs:
            return "@mail none"
        # If they do not all fit, the urgent ones must be among those named.
        first = sorted(msgs, key=lambda m: not m.urgent)
        shown = first[: len(fit([brief(m) for m in first], DISPLAY_BYTES))]
        lines = [brief(m) for m in sorted(shown, key=lambda m: m.seq)]
        if len(msgs) > len(shown):
            lines.append(f"... and {len(msgs) - len(shown)} more unread messages")
        return "\n".join(lines) + f"\n@mail urgent={int(any(m.urgent for m in msgs))}"

    return guarded(run)


def _one_line_each(title: str, msgs: list[mail.Message], room: int) -> tuple[str, int]:
    """The list, as far as there is room, and how many messages it shows."""
    lines = fit([older(m) for m in msgs], room)
    more = [f"... and {len(msgs) - len(lines)} more"] if len(msgs) > len(lines) else []
    return "\n".join([title, *lines, *more]), len(lines)


@router.get("/inbox")
def api_inbox(project: str = "", label: str = "") -> PlainTextResponse:
    """New messages in full, then one line for each one that closes itself, and one for each
    older one that is not done yet."""

    def run() -> str:
        me, every = mail.inbox(project, label)
        unread = sum(1 for m in every if not m.read_at)
        first = f"{me}: {unread} new, {len(every) - unread} older and not done."
        msgs, closing = sort_out(every)
        new = [m for m in msgs if not m.read_at]
        # A session that has just restarted needs the urgent ones first, then the newest.
        old = sorted((m for m in msgs if m.read_at), key=lambda m: (not m.urgent, -m.seq))
        urgent = [f"#{m.id}" for m in every if m.urgent and not m.over]
        if urgent:
            first = f"URGENT and not done: {', '.join(urgent[:MAX_LINES])}. {first}"
        if closing:
            first += f" {len(closing)} of these need no 'done'."
        parts = [f"{first}\n{NOTICE}"] if every else [f"{me}: no open messages."]
        if msgs:
            parts[0] += f"\n{HOW_TO_ANSWER}"
        parts += elsewhere(project, label)
        if not mail_identity.purpose_of(me):
            parts.append(NO_PURPOSE)
        room, shown = DISPLAY_BYTES - sum(map(size, parts)), []
        for msg in new:
            text = render(msg)
            if shown and size(text) > room:
                break
            parts.append(text)
            shown.append(msg)
            room -= size(text)
        left = new[len(shown) :]
        if left:
            waiting = len(left) + sum(1 for m in closing if not m.read_at)
            note = f"{waiting} more NEW messages are not shown. Run 'inbox' again to see them."
            rush = [f"#{m.id}" for m in left + closing if m.urgent and not m.over]
            if rush:
                note += f" URGENT among them: {', '.join(rush[:MAX_LINES])} ('show ID' prints one)."
            parts.append(note)
        if closing and not left:
            title = "Bookings that are over, and notices of the KB ('show ID' prints one in full):"
            text, count = _one_line_each(title, closing, room)
            parts.append(text)
            shown += closing[:count]
            room -= size(text)
        if old and not left:
            title = "Shown before and not done yet ('show ID' prints one, 'done ID' closes it):"
            parts.append(_one_line_each(title, old, room)[0])
        return "\n\n".join(parts) + f"\n@mail ids={','.join(str(m.id) for m in shown)}"

    return guarded(run)


@router.get("/show/{message_id}")
def api_show(message_id: int, project: str = "", label: str = "") -> PlainTextResponse:
    return guarded(lambda: render(mail.get(message_id, project, label)))


@router.get("/raw/{message_id}")
def api_raw(message_id: int, project: str = "", label: str = "") -> PlainTextResponse:
    """The body alone, base64 of the exact bytes sent (for checking a signature)."""
    return guarded(
        lambda: base64.b64encode(mail.get(message_id, project, label).body.encode()).decode()
    )


@router.post("/send")
def api_send(
    client_id: str = Form(),
    subject_b64: str = Form(""),  # may be left out in a reply
    body_b64: str = Form(""),
    to: str = Form(""),
    project: str = Form(""),
    label: str = Form(""),
    urgent: bool = Form(False),
    reply_to: int | None = Form(None),
) -> PlainTextResponse:
    def run() -> str:
        me = {"project": project, "label": label}
        subject, body = b64(subject_b64, "subject"), b64(body_b64, "message")
        post = mail_posts.post_behind(reply_to, **me) if reply_to else None
        if post and not to:  # what is said in a channel is answered in the channel
            # Each member's copy has an id of its own; only the post's number means the same
            # to all of them.
            text = subject or f"Reply to post {post.no}", body, client_id
            how = {"urgent": urgent, "reply_to": post.id}
            answer = mail_posts.post(post.channel, *text, **how, **me)
            return posted(*answer, *mail_posts.turn(post.channel, **me))
        if reply_to and not subject:
            subject = f"Reply to #{reply_to}"
        msg, again = mail.send(to, subject, body, client_id, urgent=urgent, reply_to=reply_to, **me)
        if again:
            return f"#{msg.id} was already sent to {msg.to_address}; nothing was sent twice."
        _, others = mail_identity.peers(project, label)
        peer = next((p for p in others if p.address == msg.to_address), None)
        return f"#{msg.id} sent to {msg.to_address}. {presence(peer)}"

    return guarded(run)


@router.post("/mark")
def api_mark(
    ids: str = Form(), done: bool = Form(False), project: str = Form(""), label: str = Form("")
) -> PlainTextResponse:
    def run() -> str:
        try:
            wanted = [int(i) for i in ids.replace(",", " ").split()]
        except ValueError:
            raise InvalidOperation("message ids are numbers") from None
        found = mail.mark(wanted, done=done, project=project, label=label)
        text = f"{'Done' if done else 'Read'}: {', '.join(f'#{i}' for i in found) or 'none'}"
        missing = sorted(set(wanted) - set(found))
        if missing:
            raise NotFound(f"{text}. Not in this mailbox: {', '.join(f'#{i}' for i in missing)}")
        return text

    return guarded(run)


@router.get("/sent")
def api_sent(project: str = "", label: str = "") -> PlainTextResponse:
    def run() -> str:
        lines = [
            f"#{m.id} (no. {m.seq}) to {m.to_address}"
            f"{mail_identity.APP_MARK if m.over_app else ''} · sent {stamp(m.created_at)} · "
            f"read {stamp(m.read_at)} · done {stamp(m.done_at)} · {one_line(m.subject)}"
            for m in mail.sent(project, label)
        ]
        channels = "What you post in a channel is not listed here: see 'board CHANNEL'."
        return "\n".join([*(lines or ["No message sent to a single session yet."]), channels])

    return guarded(run)


@router.get("/whoami")
def api_whoami(project: str = "", label: str = "") -> PlainTextResponse:
    """The caller's own address, what is left of its hour, and the server's clock."""

    def run() -> str:
        me, ordinary, urgent, now = mail.usage(project, label)
        claim = f'\nThis session says it is "{me.label}".' if me.label else ""
        return (
            f"Address: {me}\nThe KB token proves: {me.verified}{claim}\n"
            f"Purpose: {one_line(mail_identity.purpose_of(me)) or NO_PURPOSE}\n"
            f"Sent in the last hour: {ordinary} of {settings.kb_mail_hourly_limit}, and "
            f"{urgent} of {settings.kb_mail_urgent_hourly_limit} urgent\n"
            f"Largest message: {mail.MAX_BODY_BYTES} bytes\n"
            f"Server time: {now.astimezone(UTC):%Y-%m-%d %H:%M:%S} UTC"
        )

    return guarded(run)


@router.get("/peers")
def api_peers(project: str = "", label: str = "") -> PlainTextResponse:
    def run() -> str:
        me, others = mail_identity.peers(project, label)
        if not others:
            return f"This session is {me}. It has nobody to write to."
        lines = listed([peer_line(p) for p in others], DISPLAY_BYTES, ", seen longer ago or never")
        return "\n".join([f"This session is {me}.", *lines])

    return guarded(run)
