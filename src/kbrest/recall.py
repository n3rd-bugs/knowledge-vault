"""kbrest.recall — the text that the session hooks print into a Claude session (kbcore.recall).

Made for one client, ``kb-session-brief.sh``, and like session mail (kbrest.mail_http) it takes
plain form fields and answers with plain text: the hook needs nothing but bash and curl for it,
and the prompt, which a web firewall would refuse for a shell command in it, travels as base64.

The last line of every answer is :data:`END`. The hook prints nothing without it, so neither
another program at that address nor an answer that was cut off can put words into a session.
"""

from __future__ import annotations

import base64
import binascii
from typing import Annotated, Literal

from fastapi import APIRouter, Form
from fastapi.responses import PlainTextResponse

from kbcore import recall
from kbcore.errors import InvalidOperation

END = "@kb-recall"
MAX_TEXT_B64 = 48_000  # the hook sends at most 4,000 characters, of up to 4 bytes each

router = APIRouter()


@router.post("/api/recall", response_class=PlainTextResponse)
def api_recall(
    event: Annotated[Literal["prompt", "start", "reset"], Form()],
    text_b64: Annotated[str, Form(max_length=MAX_TEXT_B64)] = "",
    project: Annotated[str, Form(max_length=100)] = "",
    session: Annotated[str, Form(max_length=100)] = "",
    mailbox: Annotated[str, Form(max_length=100)] = "",
) -> str:
    said = recall.recall(event, _text(text_b64), project, session, mailbox)
    return f"{said.text}\n{END}\n"


def _text(value: str) -> str:
    try:
        # The hook may cut a character in two: that rest is not worth an error.
        return base64.b64decode(value, validate=True).decode("utf-8", "ignore")
    except binascii.Error:
        raise InvalidOperation("the text is not valid base64") from None
