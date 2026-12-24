"""kbworker.answers — the answers in question dialogs, read from the queue without a model.

A dialog of Claude Code holds the question, the options with their meaning and the answer word
for word. This module says what each answer is, who gave it and whether it is worth a note.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from kbcore import answers
from kbcore.answers import Answer, Row
from kbcore.scrub import scrub
from kbcore.session_records import PERSON, Answered, answered, asks_secret, records, speaker
from kbcore.unicode_safe import clean

logger = logging.getLogger("kbworker.watcher")

STEP = 500  # queue numbers read at once

#: Why an answer gives no note.
SECRET = "it holds a secret"
GO_AHEAD = "it only says yes or go on"
TOO_SHORT = "it is too short"
NOBODY = "no person gave it"
NO_ID = "its record has no id"

#: An answer of nothing but these words says that the work goes on, not what was decided.
_GO_AHEAD = frozenset(
    "yes yep yeah sure ok okay fine good right correct agreed please thanks "
    "continue proceed go ahead on do it that now".split()
)
_MASTER = "owner"  # the name of the master token; it belongs to no machine


def machine(sent_by: str) -> str:
    """The machine that a token's name proves: the part behind the @ of ``project@machine``, in
    small letters. ``owner`` is the master token. Any other name proves none."""
    _project, at, name = sent_by.strip().lower().rpartition("@")
    if not at:
        return name if name == _MASTER else ""
    return "" if name == _MASTER else name


def found(rows: Iterable[Row]) -> Iterator[Answer]:
    """The answers in these lines. A line that cannot be read costs one warning."""
    for row in rows:
        try:
            read = [a for record in records(row.line.encode()) for a in _answers(row, record)]
        except Exception:  # noqa: BLE001 — one odd record must not cost the others
            logger.warning("an answer in queue row %s cannot be read", row.queue_id, exc_info=True)
            continue
        yield from read


def arrived(days: int) -> Iterator[Answer]:
    """What was answered in the sessions that arrived in the last ``days`` days, each answer once:
    a resumed or forked session sends its dialogs again."""
    seen: set[str] = set()
    for _upto, some in in_steps(answers.last_id_before(days)):
        for answer in some:
            if answer.uri not in seen:
                yield answer
            if answer.uri:
                seen.add(answer.uri)


def in_steps(after: int) -> Iterator[tuple[int, Iterator[Answer]]]:
    """The answers behind queue number ``after``, with the number up to which each step reads."""
    newest = answers.newest_id()
    while after < newest:
        upto = min(after + STEP, newest)
        yield upto, found(answers.queued(after, upto))
        after = upto


def _answers(row: Row, record: dict[str, Any]) -> Iterator[Answer]:
    call, given_at = _call(record), _given_at(record, row.arrived_at)
    by_a_person = _by_a_person(record)
    for a in answered(record.get("toolUseResult")):
        quote, no_note = _judged(a)
        if not by_a_person:
            no_note = NOBODY
        uri = f"dialog:{call}#{a.place}" if call else ""
        yield Answer(
            queue_id=row.queue_id,
            project=row.project,
            sent_by=row.sent_by,
            given_at=given_at,
            uri=uri,
            quote=quote,
            no_note=no_note or ("" if uri else NO_ID),
        )


def _call(record: dict[str, Any]) -> str:
    """The id of the tool call that the dialog answers. The copies in resumed and forked
    sessions keep it; the ``uuid`` of the record, the second choice, is new in each."""
    message = record.get("message")
    blocks = message.get("content") if isinstance(message, dict) else None
    for block in blocks if isinstance(blocks, list) else []:
        if isinstance(block, dict) and isinstance(call := block.get("tool_use_id"), str) and call:
            return call
    uuid = record.get("uuid")
    return uuid if isinstance(uuid, str) else ""


def _given_at(record: dict[str, Any], arrived_at: datetime) -> datetime:
    """When it was answered, by the clock of that machine; never later than it arrived."""
    try:
        at = datetime.fromisoformat(str(record.get("timestamp")))
    except ValueError:
        at = arrived_at
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return min(at, arrived_at).astimezone(UTC)


def _by_a_person(record: dict[str, Any]) -> bool:
    """Claude Code notes who allowed the call of a tool, and in a dialog that is who answered:
    ``user_temporary`` for a person, another word for a hook or a rule of the settings."""
    allowed = record.get("permissionDecision")
    source = allowed.get("source") if isinstance(allowed, dict) else None
    named = isinstance(source, str) and not source.startswith("user")
    return not named and speaker(record) == PERSON


def _judged(a: Answered) -> tuple[str, str]:
    """The passage as it may be shown, and why it is not worth a note (empty if it is)."""
    if (a.typed or a.note) and asks_secret(a.question):
        # The scrubber knows a password by the word before it, and that stands in the question.
        return scrub(clean(f"Question: {a.question}\nAnswer: [REDACTED:answer]"))[0], SECRET
    quote = scrub(clean(a.text))[0]
    if "[REDACTED:" in quote:
        return quote, SECRET
    if a.meanings or a.note:
        return quote, ""  # also a "Yes": the description says what was decided
    if _GO_AHEAD.issuperset(re.findall(r"\w+", a.answer.lower())):
        return quote, GO_AHEAD
    return quote, TOO_SHORT if sum(map(str.isalnum, a.answer)) < 3 else ""
