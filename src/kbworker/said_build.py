"""kbworker.said_build — cut what was said in the queued transcripts into passages (PLAN.md §7.1).

``kb-worker`` calls :func:`keep_up` in every round of its loop, and ``kb said build`` runs
:func:`build` until nothing is left. Both take the rows of the queue that are not cut yet, the
oldest first, and store what was said in them with :mod:`kbcore.said`. No model is asked.

The work is polite: a few rows at a time, one short transaction for each, and nothing while the
nightly pass runs. It can be stopped at any moment: a row is stored whole or not at all, and the
next round begins with the first row that is missing.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import PureWindowsPath
from typing import NamedTuple

import psycopg

from kbcore import program_text, said, session_copies, typed_login
from kbcore.config import settings
from kbcore.db import connect, fail_fast, lock_is_held
from kbcore.queue_groups import normalise_source_uri
from kbcore.scrub import scrub
from kbcore.session_records import PERSON, PROGRAM, record_text, records, speaker
from kbcore.unicode_safe import clean
from kbworker.consolidate import ADVISORY_KEY

logger = logging.getLogger("kbworker.said_build")

SIZE = 1000  # characters of a passage; a message is cut only when it has 30 percent more
LEAD_IN = 300  # characters that go before a person's words
BATCH = 4  # rows read at once, each up to 1 MB
SLICE = 20.0  # seconds that kb-worker gives to it in one round of its loop
PAUSE = 300.0  # seconds until it looks again when nothing was left
LOCK_WAIT = "5s"  # who holds a table for longer must not hold up the rest of kb-worker

_ROLES = frozenset({"user", "assistant"})
#: Trouble of the database and not of the row, but for one of them: the name of a session can be
#: too long for the index (ProgramLimitExceeded).
_DATABASE = (psycopg.OperationalError, psycopg.InterfaceError)
#: The name of a row from a session of this server: ``/path/<session>.jsonl:0-4096#p1``. Its
#: content is plain text, the words of all speakers one after the other.
_LOCAL = re.compile(r"((?:/|[A-Za-z]:[\\/]).+):\d+-\d+(?:#p\d+)?")
#: What the program puts between the words: notices, commands and their output, what the editor
#: shows. Such a block stands in front of a typed message, and as a whole in plain text. It
#: begins a line, or follows another one: ``<bash-stdout>…</bash-stdout><bash-stderr>…``.
_BLOCK = re.compile(
    r"(?:^[ \t]*|(?<=>))"
    r"<(task-notification|system-reminder|user-prompt-submit-hook|command-(?:name|message|args)"
    r"|local-command-(?:stdout|stderr|caveat)|bash-(?:input|stdout|stderr)"
    r"|ide_(?:opened_file|selection))>",
    re.MULTILINE,
)


class Round(NamedTuple):
    """What one call of :func:`build` did."""

    rows: int
    left: bool  # more rows wait
    night: bool = False  # it stopped because the nightly pass runs


_next_look = 0.0


def keep_up() -> None:
    """One slice of the work for ``kb-worker``. Never raises: the inbox and the requested jobs
    do not wait for a passage."""
    global _next_look
    if not settings.kb_said or time.monotonic() < _next_look:
        return
    done = Round(0, left=False)
    try:
        with fail_fast():
            done = build(SLICE)
    except Exception as e:  # noqa: BLE001 — see above
        logger.error("conversations are not cut now (%s), next try later", type(e).__name__)
    if done.rows:
        logger.info("conversations: %d rows cut%s", done.rows, ", more wait" * done.left)
    _next_look = 0.0 if done.left and not done.night else time.monotonic() + PAUSE


def build(seconds: float) -> Round:
    """Cut waiting rows until none is left, the time is over or the nightly pass runs."""
    rows = last = 0
    until = time.monotonic() + seconds
    with connect() as conn:
        conn.autocommit = True
        # Spares the disk a wait for each row. A crash may lose the newest ones, together with
        # the note that they are cut, so they are cut again.
        conn.execute("SET synchronous_commit = off")
        conn.execute("SELECT set_config('lock_timeout', %s, false)", (LOCK_WAIT,))
        while not lock_is_held(conn, ADVISORY_KEY):
            batch = said.unread(conn, BATCH, after=last)
            if not batch:
                return Round(rows, left=False)
            for row in batch:
                _cut_row(conn, row)
                rows, last = rows + 1, row.id
                if time.monotonic() >= until:
                    return Round(rows, left=True)
    return Round(rows, left=True, night=True)


def _cut_row(conn: psycopg.Connection, row: said.Row) -> None:
    session = session_of(row.uri, row.id)
    try:
        pieces = passages(row)
        if pieces and pieces[0].speaker == PERSON:  # usual: the hooks send after a reply
            before = said.last_words(conn, row.project, session, pieces[0].said_at)
            pieces[0] = pieces[0]._replace(lead_in=_end_of(before))
        said.store_passages(conn, row, session, pieces)
    except Exception as e:  # noqa: BLE001 — one odd row must not hold up the rest
        if isinstance(e, _DATABASE) and not isinstance(e, psycopg.errors.ProgramLimitExceeded):
            raise  # the database, not the row
        # Its number and no text: a message can quote what it could not read.
        logger.error("queue row %d could not be cut (%s)", row.id, type(e).__name__)
        said.store_passages(conn, row, session, None)


def session_of(uri: str | None, queue_id: int) -> str:
    """The name of the session that a row came from. Of a path only the file's name is kept."""
    uri = normalise_source_uri(uri)
    if uri is None:
        return f"queue:{queue_id}"
    if local := _LOCAL.fullmatch(uri):
        return PureWindowsPath(local[1]).stem  # knows both kinds of slashes
    return uri.removeprefix("session:")


def passages(row: said.Row) -> list[said.Piece]:
    """The pieces of one row, in the order they were said.

    What one speaker says in a row goes together up to :data:`SIZE`. A person's message always
    stands alone, with the end of what was said before it: so a bare "yes, do it" is found by
    the words of the question."""
    out: list[said.Piece] = []
    for at, who, text in _said(row):
        pieces = cut(text)
        last = out[-1] if out else None
        lead_in = ""
        if last and who == PERSON:
            lead_in = _end_of(last.text)
        elif last and who == last.speaker and len(last.text) + 2 + len(pieces[0]) <= SIZE:
            out[-1] = last._replace(text=f"{last.text}\n\n{pieces.pop(0)}")
        for piece in pieces:
            out.append(said.Piece(at, who, piece, lead_in))
            lead_in = ""
    return out


def _said(row: said.Row) -> list[tuple[datetime, str, str]]:
    """Time, speaker and words of everything that was said in the row, without what a fork took
    over from its original: that is found where it was said."""
    content = session_copies.own_text(row.content, normalise_source_uri(row.uri) or "")
    found = list(records(content.encode()))
    lines = sum(1 for line in content.split("\n") if line.strip())
    # Of a piece of a transcript at most two lines do not parse, the first and the last: parts
    # of a record that was cut, usually the output of a tool. More than that, and most of the
    # lines, is plain text.
    odd = lines - len(found)
    if (odd > 2 and odd * 2 > lines) or _LOCAL.fullmatch((row.uri or "").strip()):
        text = _storable(content)
        return [(row.created_at, said.UNKNOWN, text)] if text else []
    out = []
    for record in found:
        text = record_text(record, _ROLES)
        if text and (who := speaker(record)) != PROGRAM and (text := _storable(text)):
            if who == PERSON:
                text = typed_login.prompt(text)
            out.append((_time(record.get("timestamp"), row.created_at), who, text))
    return out


def _storable(text: str) -> str:
    """``text`` without the program's blocks and sentences, without characters that Postgres
    refuses and without secrets. The scrub comes before the cut: half a secret has no form that a
    rule knows."""
    return scrub(clean(program_text.inner(_without_blocks(text))))[0].strip()


def _without_blocks(text: str) -> str:
    """``text`` without what the program put into it. Of a notice an agent's report stays."""
    out, end = [], 0
    unclosed = set()
    for opening in _BLOCK.finditer(text):
        tag = opening[1]
        if opening.start() < end or tag in unclosed:
            continue
        closing = text.find(f"</{tag}>", opening.end())
        if closing < 0:  # somebody only wrote about it
            unclosed.add(tag)
            continue
        out.append(text[end : opening.start()])
        end = closing + len(tag) + 3
        if tag == "task-notification":
            block = text[opening.start() : end]
            out.append(record_text({"type": "user", "content": block}, _ROLES))
    return "".join([*out, text[end:]])


def _time(stamp: object, arrived: datetime) -> datetime:
    """When it was said; when it arrived, where the record has no time or one that cannot be.
    A message from the future would stand before all others for ever, and one from the edge of
    the calendar cannot be read back, so every search that finds it would fail."""
    try:
        at = datetime.fromisoformat(stamp)  # type: ignore[arg-type]
        at = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError):
        return arrived
    return at if at < arrived + timedelta(days=1) else arrived  # a clock may be a little fast


def cut(text: str, size: int = SIZE) -> list[str]:
    """``text`` in pieces of about ``size`` characters, cut at a blank line, else at the end of
    a line, of a sentence, of a word. Nothing is lost but the space at a cut."""
    out = []
    text = text.strip()
    while len(text) > size * 1.3:
        head = text[:size]
        ends = ("\n\n", "\n", ". ", " ")
        at = next((p + len(end) for end in ends if (p := head.rfind(end)) >= size // 2), size)
        out.append(text[:at].strip())
        text = text[at:].strip()
    if text:
        out.append(text)
    return out


def _end_of(text: str) -> str:
    """The last :data:`LEAD_IN` characters of ``text``, from the beginning of a word."""
    if len(text) <= LEAD_IN:
        return text
    return text[-LEAD_IN:].split(None, 1)[-1]
