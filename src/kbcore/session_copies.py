"""kbcore.session_copies — what a forked conversation took over from its original.

A fork ("/branch", "Fork session" in the editor) begins with a copy of all that was said before.
Since December 2026 Claude Code writes each copied record anew, with another id and with
``forkedFrom`` = the session and the message that it copied. So a fork shares no byte with its
original, and the resend guard (:mod:`kbcore.queue_guard`), which compares whole pieces, let it
pass: of the 18.8 million characters that waited on 24 December 2026, 8.6 million were copies.

Every session sends its own text, in order and without a gap. So a copied record is the business
of the session that it was copied from as soon as a piece of that one arrived after the record
was written. If that session is a fork as well, the same rule sends the record on to ITS
original; each one is read once, where it was written. When the KB does not know the original,
or no longer heard from it when the record was written, the copy is read like any other text.

Two callers: a piece that holds nothing but such copies is not stored
(:mod:`kbcore.queue_enqueue`), and the nightly pass leaves them out of what it reads
(``kbworker.prep``). ``KB_INGEST_RESEND_GUARD`` switches off both.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import psycopg

from kbcore import queue_guard
from kbcore.config import settings
from kbcore.db import connect

_MARK = '"forkedFrom"'  # a cheap look before the JSON is read; inside a message it is escaped
#: Records that can hold words. The rest is bookkeeping.
_TALK = ("user", "assistant", "attachment")


def own_text(text: str, uri: str, *, kept: list[int] | None = None) -> str:
    """Leave copies out. If that shifts line numbers, keep the originals for the queue times."""
    if _MARK not in text or not settings.kb_ingest_resend_guard:
        return text
    with connect() as conn:
        return _split(conn, text, uri, kept)[0]


def original_of(conn: psycopg.Connection, text: str, uri: str) -> queue_guard.PriorRow | None:
    """The newest row of the session that ``text`` was copied from. None if it says anything of
    its own, or anything that the KB may not get from the original."""
    if _MARK not in text:
        return None
    own, origin = _split(conn, text, uri)
    return origin if all(map(_says_nothing, own.split("\n"))) else None


def _split(
    conn: psycopg.Connection, text: str, uri: str, kept: list[int] | None = None
) -> tuple[str, queue_guard.PriorRow | None]:
    """The text without the copies, and the row that vouches for the last of them. With them
    goes the bookkeeping that lies between them, which bears no mark of its own."""
    newest: dict[str, tuple[queue_guard.PriorRow, datetime] | None] = {}
    lines, copies, origin = text.split("\n"), set(), None
    for i, line in enumerate(lines):
        if (source := _source(line)) is None or source[0] == uri:
            continue
        session, written = source
        if session not in newest:
            newest[session] = queue_guard.newest_piece(conn, session)
        if (known := newest[session]) is not None and written <= known[1]:
            copies.add(i)
            origin = known[0]
    if not copies:
        return text, None
    last = max(copies)
    own = [i for i in range(last) if i not in copies and not _says_nothing(lines[i])]
    own.extend(range(last + 1, len(lines)))
    if kept is not None:
        kept.extend(own)
    return "\n".join(lines[i] for i in own), origin


def _source(line: str) -> tuple[str, datetime] | None:
    """The session that a record was copied from, and when it was written there."""
    record = _record(line) if _MARK in line else None
    source = record.get("forkedFrom") if record else None
    session = source.get("sessionId") if isinstance(source, dict) else None
    if record is None or not isinstance(session, str):
        return None
    try:
        written = datetime.fromisoformat(record["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None
    return (f"session:{session}", written) if written.tzinfo else None


def _record(line: str) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):  # nested 50,000 deep: no Claude Code writes that
        return None
    return record if isinstance(record, dict) else None


def _says_nothing(line: str) -> bool:
    """Bookkeeping. A line that does not parse is none: it may be the half of a long record."""
    if not line.strip():
        return True
    record = _record(line)
    return record is not None and (record.get("type") or record.get("role")) not in _TALK
