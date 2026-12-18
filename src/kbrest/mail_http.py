"""kbrest.mail_http — what every session-mail endpoint needs: errors as plain sentences, and
text that arrives as base64 (a web firewall in front of the KB blocks plain text that
contains shell commands, KB 498).

Every answer ends with the line END. The script believes no answer without it, so neither
another program at that address nor an answer that was cut off can pass for the KB.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable

from fastapi import APIRouter
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse
from fastapi.routing import APIRoute

from kbcore import mail
from kbcore.errors import InvalidOperation, KBError, NotFound

END = "@kb-mail"


def b64(value: str, what: str) -> str:
    try:
        return base64.b64decode(value, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise InvalidOperation(f"the {what} is not valid UTF-8 text") from None


def guarded(call: Callable[[], str]) -> PlainTextResponse:
    """Run one endpoint; a domain error becomes its own plain sentence."""
    status = 200
    try:
        text = call()
    except mail.MailLimit as e:
        status, text = 429, str(e)
    except NotFound as e:
        status, text = 404, str(e)
    except InvalidOperation as e:
        status, text = 400, str(e)
    except KBError:
        status, text = 503, "the KB cannot answer right now"
    return _answer(text, status)


def _answer(text: str, status: int) -> PlainTextResponse:
    return PlainTextResponse(f"{text}\n{END}\n", status_code=status)


class _Route(APIRoute):
    """A request with a missing or malformed field gets a plain sentence too, not JSON."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def run(request):
            try:
                return await handle(request)
            except RequestValidationError as e:
                names = sorted({str(err["loc"][-1]).removesuffix("_b64") for err in e.errors()})
                return _answer(f"missing or not understood: {', '.join(names)}", 400)

        return run


def new_router() -> APIRouter:
    return APIRouter(
        prefix="/api/mail", default_response_class=PlainTextResponse, route_class=_Route
    )
