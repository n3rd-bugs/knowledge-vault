"""kbrest.mail_channels — the channel endpoints of session mail (rules: kbcore.mail_channels and
kbcore.mail_posts). Same client, same form fields and plain-text answers as kbrest.mail."""

from __future__ import annotations

from fastapi import APIRouter, Form
from fastapi.responses import PlainTextResponse

from kbcore import mail_channels, mail_posts
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbrest.mail_http import b64, guarded
from kbrest.mail_text import DISPLAY_BYTES, board_text, channel_text, fit, post_text, posted

router = APIRouter(prefix="/api/mail", default_response_class=PlainTextResponse)


@router.get("/channels")
def api_channels(project: str = "", label: str = "") -> PlainTextResponse:
    def run() -> str:
        me, found = mail_channels.channels(project, label)
        if not found:
            return "There are no channels yet. The owner creates them on the KB's web page."
        texts = fit([channel_text(c, str(me)) for c in found], DISPLAY_BYTES)
        if len(found) > len(texts):
            texts.append(f"... and {len(found) - len(texts)} more")
        return "\n".join(texts)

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
        return f"{me} is registered. Everyone who can write to it sees this purpose."

    return guarded(run)


@router.post("/post")
def api_post(
    channel: str = Form(),
    client_id: str = Form(),
    subject_b64: str = Form(),
    body_b64: str = Form(),
    until: str = Form(""),
    urgent: bool = Form(False),
    project: str = Form(""),
    label: str = Form(""),
) -> PlainTextResponse:
    def run() -> str:
        return posted(
            *mail_posts.post(
                channel,
                b64(subject_b64, "subject"),
                b64(body_b64, "message"),
                client_id,
                project=project,
                label=label,
                urgent=urgent,
                until=until,
            )
        )

    return guarded(run)


@router.get("/board")
def api_board(
    channel: str, number: int = 0, project: str = "", label: str = ""
) -> PlainTextResponse:
    """The board, or with ``number`` one post in full."""

    def run() -> str:
        if number:
            return post_text(*mail_posts.read_post(channel, number, project, label))
        return board_text(*mail_posts.board(channel, project, label))

    return guarded(run)


@router.post("/take-down")
def api_take_down(
    channel: str = Form(), number: int = Form(), project: str = Form(""), label: str = Form("")
) -> PlainTextResponse:
    def run() -> str:
        post = mail_posts.take_down(channel, number, project, label)
        if not post.until_at:
            raise InvalidOperation(f"post {number} was never on the board")
        return f"Post {number} is off the board of {channel}. The others in the channel are told."

    return guarded(run)
