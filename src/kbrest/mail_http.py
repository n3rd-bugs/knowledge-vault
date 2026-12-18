"""kbrest.mail_http — what every session-mail endpoint needs: errors as plain sentences, and
text that arrives as base64 (a web firewall in front of the KB blocks plain text that
contains shell commands, KB 498)."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable

from fastapi.responses import PlainTextResponse

from kbcore import mail
from kbcore.errors import InvalidOperation, KBError, NotFound


def b64(value: str, what: str) -> str:
    try:
        return base64.b64decode(value, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise InvalidOperation(f"the {what} is not valid UTF-8 text") from None


def guarded(call: Callable[[], str | None]) -> PlainTextResponse:
    """Run one endpoint; a domain error becomes its own plain sentence."""
    try:
        text = call()
    except mail.MailLimit as e:
        return PlainTextResponse(str(e), status_code=429)
    except NotFound as e:
        return PlainTextResponse(str(e), status_code=404)
    except InvalidOperation as e:
        return PlainTextResponse(str(e), status_code=400)
    except KBError:
        return PlainTextResponse("the KB cannot answer right now", status_code=503)
    if text is None:
        return PlainTextResponse(status_code=204)
    return PlainTextResponse(text + "\n")
