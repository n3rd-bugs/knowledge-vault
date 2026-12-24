"""kbcore.session_state — the last words of each Claude session, for the owner's page "status".

One row per session in ``session_states``, written over by each new piece of its transcript as
it arrives (:func:`kbcore.queue_enqueue.enqueue`), and read by the owner alone
(:mod:`kbcore.session_board`). It is a state, not knowledge: never searched, embedded, recalled
or mined. This module is the only writer; with ``KB_STATUS_DAYS`` 0, the default, it writes
nothing.

The arrival of a transcript must not suffer from it: whatever goes wrong here is one warning in
the log, and the piece is stored as ever.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import psycopg

from kbcore import queue_guard, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation
from kbcore.scrub import scrub
from kbcore.session_question import question
from kbcore.session_records import CLAUDE, PERSON, record_text, records, speaker

logger = logging.getLogger("kbcore.session_state")

ANSWER_MAX = 300
ASKS_MAX = 200
NAME_MAX = 80
_LOCK_WAIT = "2s"  # nothing holds a row here for longer than it takes to write it
_SET_LOCK_WAIT = "SELECT set_config('lock_timeout', %s, true)"
_TALK = frozenset({"user", "assistant"})
_QUESTIONS, _PLAN = "AskUserQuestion", "ExitPlanMode"
#: What the editor puts in front of a typed message, and the marks of Markdown. No pattern here may
#: search a long run of blanks from each of its places: a piece with 200,000 of them would hold up
#: its arrival, and everybody else's, for minutes.
_FROM_EDITOR = re.compile(r"\s*<(ide_[a-z_]+|system-reminder)>.*?</\1>", re.DOTALL)
_MARKS = re.compile(r"\*\*|^[ \t]*#+(?=\s)", re.MULTILINE)
_JOINERS = "\u200c\u200d"  # not printable by themselves, but parts of words and emoji


@dataclass(frozen=True)
class Piece:
    """The state in which one piece of a transcript leaves its session."""

    last_at: datetime | None
    title: str
    first_words: str
    answer: str
    asks: str
    copied_from: str | None  # the session that this one began as a copy of


@dataclass
class _Talk:
    """What Claude and the person said and did, up to one record."""

    own: bool = False  # one of them spoke, or Claude worked
    first: str = ""
    answer: str = ""
    at_answer: bool = False  # nothing came after it
    dialogs: dict[str, str] = field(default_factory=dict)  # open ones, by the id of the call

    def claude(self, words: str, blocks: list[dict[str, Any]]) -> None:
        self.own = True
        if words:
            self.answer, self.at_answer = words, True
            self.dialogs.clear()
        for call in blocks:
            if call.get("type") == "tool_use":
                self.at_answer = False
                if call.get("name") in (_QUESTIONS, _PLAN):
                    self.dialogs[str(call.get("id"))] = _asked_in(call)

    def person(self, words: str, blocks: list[dict[str, Any]]) -> bool:
        """False if the record holds neither words nor the result of a tool. Results come under
        the person's name, and so do the answers of a dialog. A result alone is the work of a
        tool; but a dialog that the person refused leaves nothing else, marked as an error."""
        results = [b for b in blocks if b.get("type") == "tool_result"]
        if not results:
            words = _typed(words)
            self.first = self.first or words
        if words or any(result.get("is_error") for result in results):
            self.own = True
        if words:
            self.dialogs.clear()
        for result in results:
            self.dialogs.pop(str(result.get("tool_use_id")), None)
        if words or results:
            self.at_answer = False
        return bool(words or results)


def arriving(kind: str, uri: str | None, text: str) -> Piece | None:
    """:func:`read_piece` for what is sent to the queue. None while the feature is off, for all
    that is no piece of a transcript, and when the text cannot be read."""
    if settings.kb_status_days <= 0 or not queue_guard.is_transcript_chunk(kind, uri):
        return None
    try:
        return read_piece(text)
    except Exception as e:  # noqa: BLE001 — see the module docstring
        logger.warning("the state of a session was not read (%s)", type(e).__name__)
        return None


def read_piece(text: str) -> Piece | None:
    """The state at the end of a piece; None if the session itself says and does nothing in it.

    Not the session's own are the words of its agents, of another session, of the program and of
    the summary at a compaction (:func:`kbcore.session_records.speaker`), and all that a copy
    (a fork) took over from its original."""
    talk = _Talk()
    last_at = original = None
    given = made = ""
    for record in records(text.encode("utf-8", "replace")):
        if isinstance(source := record.get("forkedFrom"), dict):
            original = source.get("sessionId") or original
            continue
        given, made = record.get("customTitle") or given, record.get("aiTitle") or made
        who = speaker(record)
        if who not in (CLAUDE, PERSON) or record.get("isMeta"):
            continue
        words, blocks = record_text(record, _TALK, notices=True), _blocks(record)
        if who == CLAUDE:
            talk.claude(words, blocks)
        elif not talk.person(words, blocks):
            continue
        last_at = _time(record.get("timestamp")) or last_at
    if not talk.own:
        return None
    answer = _safe(talk.answer)
    if talk.dialogs:
        asks = _short(_safe([*talk.dialogs.values()][-1]), ASKS_MAX)
    else:
        asks = _short(question(answer), ASKS_MAX, end=True) if talk.at_answer else ""
    return Piece(
        last_at=last_at,
        title=_short(_safe(given or made), NAME_MAX),
        first_words=_short(_safe(talk.first), NAME_MAX),
        answer=_short(answer, ANSWER_MAX),
        asks=asks,
        copied_from=original if isinstance(original, str) else None,
    )


def note(
    conn: psycopg.Connection,
    project: str,
    meta: dict[str, Any],
    piece: Piece,
    arrived: datetime | None = None,
) -> bool:
    """Keep the state that a piece brought, inside the transaction that stores the piece and its
    ``meta``. ``arrived`` is when that was, if not now. Never raises: a failure takes back only
    what was done here, and the answer is False."""
    try:
        with conn.transaction():
            usual = conn.execute("SHOW lock_timeout").fetchone()[0]
            conn.execute(_SET_LOCK_WAIT, (_LOCK_WAIT,))
            _keep(conn, project, meta, piece, arrived)
            conn.execute(_SET_LOCK_WAIT, (usual,))  # for what follows in this transaction
    except Exception as e:  # noqa: BLE001 — see the module docstring
        why = (str(e).splitlines() or [""])[0]
        logger.warning("the state of a session was not kept (%s: %s)", type(e).__name__, why)
        return False
    return True


def fill(days: int) -> int:
    """Keep the states of the pieces that arrived in the last ``days`` days, in their order, and
    say how many pieces had one. For the day on which the feature is switched on: the rows are
    those that the arrival would have written, and a second run changes nothing. As there, a
    piece that cannot be read costs one warning."""
    scope.require_owner("the state of the sessions")
    if settings.kb_status_days <= 0:
        raise InvalidOperation("KB_STATUS_DAYS is 0, so the state of the sessions is not kept")
    with connect() as conn:
        ids = conn.execute(
            "SELECT id FROM ingest_queue WHERE kind = 'session' "
            "AND meta->>'source_uri' LIKE 'session:%%' "
            "AND created_at > now() - make_interval(days => %s) ORDER BY id",
            (days,),
        ).fetchall()
    kept = 0
    for (id_,) in ids:
        with transaction() as conn:  # one each: a piece that arrives must not wait for this
            project, text, meta, arrived = conn.execute(
                "SELECT project, content, meta, created_at FROM ingest_queue WHERE id = %s", (id_,)
            ).fetchone()
            piece = arriving("session", meta["source_uri"], text)
            kept += piece is not None and note(conn, project, meta, piece, arrived)
    return kept


def _keep(
    conn: psycopg.Connection,
    project: str,
    meta: dict[str, Any],
    piece: Piece,
    arrived: datetime | None,
) -> None:
    """A piece that is older than the known state changes nothing: it can be sent again, and two
    can arrive in the wrong order. A machine whose clock is fast gets no session ahead of now.

    What a copy says ends the waiting of its original. A copy names that in its own records, or
    it does not and the hook, which leaves out what both have, says how its id begins."""
    flush = meta.get("flush") or {}
    sender = str(meta.get("submitted_by") or "")
    row = conn.execute(
        """
        INSERT INTO session_states AS known
               (project, session, machine, title, first_words, last_at, answer, asks)
        VALUES (%(project)s, %(session)s, %(machine)s, %(title)s, %(first_words)s,
                least(%(last_at)s::timestamptz, coalesce(%(arrived)s::timestamptz, now())),
                %(answer)s, %(asks)s)
        ON CONFLICT (project, session) DO UPDATE
           SET machine = coalesce(nullif(EXCLUDED.machine, ''), known.machine),
               title = coalesce(nullif(EXCLUDED.title, ''), known.title),
               first_words = coalesce(nullif(known.first_words, ''), EXCLUDED.first_words),
               last_at = EXCLUDED.last_at,
               answer = coalesce(nullif(EXCLUDED.answer, ''), known.answer),
               asks = EXCLUDED.asks
         WHERE known.last_at <= EXCLUDED.last_at
        RETURNING last_at
        """,
        {
            "project": project,
            "session": meta["source_uri"],
            "machine": sender.rpartition("@")[2] if "@" in sender else flush.get("box") or "",
            "title": piece.title,
            "first_words": piece.first_words,
            "last_at": piece.last_at or _time(flush.get("mtime")),
            "arrived": arrived,
            "answer": piece.answer,
            "asks": piece.asks,
        },
    ).fetchone()
    original = str(piece.copied_from or flush.get("branch_of") or "")
    if row is not None and len(original) >= 8:  # of a shorter beginning nobody knows whose it is
        conn.execute(
            "UPDATE session_states SET went_on_at = greatest(went_on_at, %s) "
            "WHERE project = %s AND starts_with(session, %s) AND session <> %s",
            (row[0], project, f"session:{original}", meta["source_uri"]),
        )


def _blocks(record: dict[str, Any]) -> list[dict[str, Any]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _typed(text: str) -> str:
    """``text`` without what the editor put in front of it."""
    begin = 0
    while block := _FROM_EDITOR.match(text, begin):
        begin = block.end()
    return text[begin:].strip()


def _asked_in(call: dict[str, Any]) -> str:
    """What an open dialog asks: its questions, or whether its plan is all right."""
    given = call.get("input")
    given = given if isinstance(given, dict) else {}
    if call.get("name") == _PLAN:
        return f"Is this plan all right?\n{given.get('plan') or ''}"
    asked = given.get("questions")
    texts = [q.get("question") for q in asked or [] if isinstance(q, dict)]
    return " ".join(t for t in texts if isinstance(t, str)) or "A dialog with a question is open."


def _time(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _safe(text: Any) -> str:
    """The transcript was scrubbed as JSON, where a line break or a quotation mark in a text is
    written in another way. So the text itself is scrubbed once more, and before it is cut."""
    return scrub(text)[0] if isinstance(text, str) else ""


def _short(text: str, limit: int, *, end: bool = False) -> str:
    """``text`` on one line and without marks of Markdown, cut at a word: its beginning, or its
    ``end``."""
    line = " ".join(_MARKS.sub("", text).split())
    if len(line) > limit and end:
        part = line[-limit:]
        blank = part.find(" ", 0, limit // 2)
        line = "…" + part[max(blank, 0) + 1 :]
    elif len(line) > limit:
        part = line[:limit]
        blank = part.rfind(" ", limit // 2)
        line = part[: blank if blank > 0 else limit - 1] + "…"
    return "".join(c if c.isprintable() or c in _JOINERS else "\ufffd" for c in line)
