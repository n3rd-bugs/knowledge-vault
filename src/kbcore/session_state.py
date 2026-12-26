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

from kbcore import queue_guard, scope, typed_login
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation
from kbcore.scrub import scrub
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
    copied_at: datetime | None


@dataclass
class _Talk:
    """What Claude and the person said and did, up to one record."""

    own: bool = False  # one of them spoke, or Claude worked
    first: str = ""
    answer: str = ""
    dialogs: dict[str, str] = field(default_factory=dict)  # open ones, by the id of the call

    def claude(self, words: str, blocks: list[dict[str, Any]]) -> None:
        self.own = True
        if words:
            self.answer = words
            self.dialogs.clear()
        for call in blocks:
            if call.get("type") == "tool_use" and call.get("name") in (_QUESTIONS, _PLAN):
                self.dialogs[str(call.get("id"))] = _asked_in(call)

    def person(self, words: str, blocks: list[dict[str, Any]], at: datetime | None) -> bool:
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
            # Tool activity can move last_at before Claude replies.
            when = f" at {at.astimezone(UTC):%Y-%m-%d %H:%M} UTC" if at else ""
            self.answer = f"No answer yet to your message{when}."
            self.dialogs.clear()
        for result in results:
            self.dialogs.pop(str(result.get("tool_use_id")), None)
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
    last_at = original = copied_at = None
    given = made = ""
    for record in records(text.encode("utf-8", "replace")):
        if isinstance(source := record.get("forkedFrom"), dict):
            original = source.get("sessionId")
            copied_at = _time(record.get("timestamp"))
            continue
        given, made = record.get("customTitle") or given, record.get("aiTitle") or made
        who = speaker(record)
        if who not in (CLAUDE, PERSON) or record.get("isMeta"):
            continue
        words, blocks = record_text(record, _TALK, notices=True), _blocks(record)
        at = _time(record.get("timestamp"))
        if who == CLAUDE:
            talk.claude(words, blocks)
        elif not talk.person(words, blocks, at):
            continue
        last_at = at or last_at
    if not talk.own:
        return None
    # A question in the words of an answer does not count (owner's decision of 2026-12-25): no
    # rule can tell it from an offer such as "Shall I clean up as well?".
    asks = [*talk.dialogs.values()][-1] if talk.dialogs else ""
    return Piece(
        last_at=last_at,
        title=_short(_safe(given or made), NAME_MAX),
        first_words=_short(typed_login.prompt(_safe(talk.first)), NAME_MAX),
        answer=_short(_safe(talk.answer), ANSWER_MAX),
        asks=_short(_safe(asks), ASKS_MAX),
        copied_from=original if isinstance(original, str) else None,
        copied_at=copied_at,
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

    Only a question open when the copy branched can go with it. The hook's branch_of alone
    gives no time. A later question can arrive after the copy and must wait in its own right."""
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
               went_on_at = CASE WHEN EXCLUDED.asks <> '' AND
                                 (EXCLUDED.last_at, EXCLUDED.asks) <> (known.last_at, known.asks)
                                 THEN NULL ELSE known.went_on_at END,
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
    original = piece.copied_from or ""
    if row is not None and len(original) >= 8:
        conn.execute(
            "UPDATE session_states SET went_on_at = greatest(went_on_at, %s) "
            "WHERE project = %s AND session = %s AND session <> %s "
            "AND asks <> '' AND last_at <= %s",
            (row[0], project, f"session:{original}", meta["source_uri"], piece.copied_at),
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


def _short(text: str, limit: int) -> str:
    """``text`` on one line and without marks of Markdown, cut at a word."""
    line = " ".join(_MARKS.sub("", text).split())
    if len(line) > limit:
        part = line[:limit]
        blank = part.rfind(" ", limit // 2)
        line = part[: blank if blank > 0 else limit - 1] + "…"
    return "".join(c if c.isprintable() or c in _JOINERS else "\ufffd" for c in line)
