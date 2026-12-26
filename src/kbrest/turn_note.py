"""kbrest.turn_note — ``POST /api/mail/turn``: a line or two for the phone about the turn that has
just ended (:mod:`kbcore.turn_note`), or about a dialog that nobody has answered yet
(:mod:`kbcore.dialog_note`).

``notify-complete.sh`` asks for it through ``kb-mail.sh turn``, with the event that Claude Code
gave it. It stands beside the session mail because it needs the same two things: a request that
every enrolled machine can send with its own key for the project, and an answer whose last line
says that it is the KB's. Another key gets no answer: a note costs time on this server, and the
push that it is for goes to the owner's phone.
"""

from __future__ import annotations

import json

from fastapi import Form
from fastapi.responses import PlainTextResponse

from kbcore import compress, dialog_note, mail_identity, turn_note
from kbcore.errors import InvalidOperation
from kbrest.mail_http import guarded, new_router

router = new_router()


@router.post("/turn")
def api_turn(
    event_gz_b64: str = Form(), project: str = Form(""), label: str = Form("")
) -> PlainTextResponse:
    """The note as plain text, one line each; nothing while the feature is off."""

    def run() -> str:
        mail_identity.whoami(project, label)
        try:
            event = json.loads(compress.decode_transcript_gz(event_gz_b64))
        except (ValueError, RecursionError):
            raise InvalidOperation("the event is not JSON") from None
        event = event if isinstance(event, dict) else {}
        if isinstance(tool := event.get("tool_name"), str):
            return "\n".join(dialog_note.lines(tool, event.get("tool_input")))
        said = event.get("last_assistant_message")
        return "\n".join(turn_note.lines(said if isinstance(said, str) else ""))

    return guarded(run)
