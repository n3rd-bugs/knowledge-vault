"""kbrest.mail_channels — the channel endpoints of session mail (rules: kbcore.mail_channels and
kbcore.mail_posts). Same client, same form fields and plain-text answers as kbrest.mail."""

from __future__ import annotations

from fastapi import Form
from fastapi.responses import PlainTextResponse

from kbcore import mail_channels, mail_posts
from kbcore.config import settings
from kbcore.errors import InvalidOperation, NotFound
from kbcore.mail_text import (
    DISPLAY_BYTES,
    board_text,
    channel_text,
    listed,
    post_text,
    posted,
    stamp,
)
from kbrest.mail_http import b64, guarded, new_router

router = new_router()


@router.get("/channels")
def api_channels(name: str = "", project: str = "", label: str = "") -> PlainTextResponse:
    """Every channel, or those with ``name`` in their name."""

    def run() -> str:
        wanted = mail_channels.clean_name(name)
        me, every = mail_channels.channels(project, label)
        found = [c for c in every if wanted in c.name]
        if not every:
            return "There are no channels yet. The owner creates them on the KB's web page."
        if not found:
            raise NotFound(f"no channel has {wanted!r} in its name; 'channels' lists them all")
        # The one with exactly this name comes first, with everyone who is in it.
        found.sort(key=lambda c: c.name != wanted)
        whole = found[0] if len(found) == 1 or found[0].name == wanted else None
        texts = [channel_text(c, str(me), len(c.members) if c is whole else 10) for c in found]
        more = ". 'channels WORD' lists those with WORD in their name"
        return "\n".join(listed(texts, DISPLAY_BYTES, more))

    return guarded(run)


@router.post("/join")
def api_join(
    channel: str = Form(), reason_b64: str = Form(), project: str = Form(""), label: str = Form("")
) -> PlainTextResponse:
    def run() -> str:
        me, found = mail_channels.ask(channel, b64(reason_b64, "reason"), project, label)
        if found.state(str(me)) == "member":
            return f"{me} is already in the channel {found.name}."
        tell = "Tell the owner now: they decide on the KB's web page, under 'mail'."
        if settings.kb_web_public_url:
            where = mail_channels.web_address(found.id)
            tell = f"Give the owner this address now, they decide there: {where}"
        return (
            f"{me} has asked to join {found.name}.\n{tell}\n"
            "You get a message here when it is decided."
        )

    return guarded(run)


@router.post("/leave")
def api_leave(
    channel: str = Form(), project: str = Form(""), label: str = Form("")
) -> PlainTextResponse:
    def run() -> str:
        me, still = mail_channels.leave(channel, project, label)
        text = f"{me} has left {channel}."
        if still:
            numbers = ", ".join(map(str, still))
            text += f" Still on its board: your post(s) {numbers}. 'take-down {channel} NO' works."
        return text

    return guarded(run)


@router.post("/register")
def api_register(
    purpose_b64: str = Form(), project: str = Form(""), label: str = Form("")
) -> PlainTextResponse:
    def run() -> str:
        me = mail_channels.register(b64(purpose_b64, "purpose"), project, label)
        return (
            f"{me} is registered. Everyone who can write to it sees this purpose, and so does "
            "everyone in its channels."
        )

    return guarded(run)


@router.post("/post")
def api_post(
    channel: str = Form(),
    client_id: str = Form(),
    subject_b64: str = Form(),
    body_b64: str = Form(""),
    until: str = Form(""),
    urgent: bool = Form(False),
    project: str = Form(""),
    label: str = Form(""),
) -> PlainTextResponse:
    def run() -> str:
        answer = mail_posts.post(
            channel,
            b64(subject_b64, "subject"),
            b64(body_b64, "message"),
            client_id,
            project=project,
            label=label,
            urgent=urgent,
            until=until,
        )
        # The others in the channel look at the board, not at old mail.
        no_end = "It is not on the board, because it was sent without --until."
        return posted(*answer, *mail_posts.turn(channel, project, label), no_end)

    return guarded(run)


@router.get("/board")
def api_board(
    channel: str, number: int = 0, project: str = "", label: str = ""
) -> PlainTextResponse:
    """The board, or with ``number`` one post in full."""

    def run() -> str:
        if number:
            return post_text(*mail_posts.read_post(channel, number, project, label))
        me = project, label
        return board_text(*mail_posts.board(channel, *me), *mail_posts.turn(channel, *me))

    return guarded(run)


@router.post("/take-down")
def api_take_down(
    channel: str = Form(), number: int = Form(), project: str = Form(""), label: str = Form("")
) -> PlainTextResponse:
    def run() -> str:
        post = mail_posts.take_down(channel, number, project, label)
        if not post.until_at:
            raise InvalidOperation(f"post {number} was never on the board")
        if not post.taken_down_at:
            return f"Post {number} is off the board already: its time ended {stamp(post.until_at)}."
        return f"Post {number} is off the board of {post.channel}. The others in it are told."

    return guarded(run)
