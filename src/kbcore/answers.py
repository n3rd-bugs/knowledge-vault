"""kbcore.answers — what was answered in Claude Code's question dialogs.

A dialog comes back as one record of a transcript (:mod:`kbcore.session_records`), so its
answers lie in the queue as soon as a session is sent. All SQL about them is here;
:mod:`kbworker.answers` decides what an answer says and whether it is worth a note.
"""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from kbcore import scope
from kbcore.db import connect

#: Stands in every record of an answered dialog. In a text that only quotes one the marks are
#: escaped, so hardly any other line is fetched.
_ANSWERS = '"answers":'


class Row(NamedTuple):
    """One line of a queue row that may hold a dialog."""

    queue_id: int
    project: str
    arrived_at: datetime
    sent_by: str  # the name of the token that sent it
    line: str


class Answer(NamedTuple):
    """One answered question, as it was read from the queue."""

    queue_id: int
    project: str
    sent_by: str
    given_at: datetime
    uri: str  # the same in every copy of the dialog
    quote: str  # the passage as the night reads it
    no_note: str  # why it is not worth a note; empty if it is


def newest_id() -> int:
    """The highest number in the queue; 0 while it is empty."""
    with connect() as conn:
        return conn.execute("SELECT coalesce(max(id), 0) FROM ingest_queue").fetchone()[0]


def last_id_before(days: int) -> int:
    """The highest number of a queue row older than ``days`` days; 0 without one."""
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM ingest_queue WHERE created_at < now() - make_interval(days => %s) "
            "ORDER BY id DESC LIMIT 1",
            (days,),
        ).fetchone()
    return row[0] if row else 0


def queued(after: int, upto: int) -> list[Row]:
    """The lines with a dialog in the queue rows behind ``after``, up to ``upto``. A row can hold
    a megabyte, so Postgres picks the lines."""
    scope.require_owner("the answers in the queue")
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT q.id, q.project, q.created_at, coalesce(q.meta->>'submitted_by', ''), l.line
              FROM ingest_queue q
             CROSS JOIN LATERAL string_to_table(q.content, E'\\n') WITH ORDINALITY AS l(line, n)
             WHERE q.id > %(after)s AND q.id <= %(upto)s AND q.kind = 'session'
               AND strpos(q.content, %(mark)s) > 0 AND strpos(l.line, %(mark)s) > 0
             ORDER BY q.id, l.n
            """,
            {"after": after, "upto": upto, "mark": _ANSWERS},
        ).fetchall()
    return [Row(*row) for row in rows]
