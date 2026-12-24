"""kbcore.said — what was said in past conversations, for the owner alone (PLAN.md §5.4).

``ingest_queue`` keeps every transcript, but as JSON between tool output, where no search finds
a sentence. :mod:`kbworker.said_build` cuts the words out of it into passages (migration 029),
and this module is the only one that reads or writes them.

A passage is a copy and no knowledge: it has no trust, no item number and no embedding. Recall,
deep search, the nightly pass and the search test never see one, and no note may be made from it
(tests/test_said_build.py keeps every other module away from the table). Off unless ``KB_SAID``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import NamedTuple

import psycopg

from kbcore import scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation

#: Whose words stand in an old row of plain text, where no record says it.
UNKNOWN = "unknown"


class Row(NamedTuple):
    """A row of the queue that is not cut yet."""

    id: int
    project: str
    content: str
    uri: str | None
    created_at: datetime


class Piece(NamedTuple):
    """A passage before it is stored."""

    said_at: datetime
    speaker: str
    text: str
    lead_in: str = ""  # the end of what was said before a person's words


class Status(NamedTuple):
    """How far the building is."""

    cut: int
    failed: int  # of these: could not be cut
    waiting: int
    passages: int
    size: int  # bytes on the disk, with the indexes


# A document that was sent in to be read (doc://...) is no conversation, and a marked duplicate
# holds the words of another row.
_WAITING = """
    FROM ingest_queue q
    WHERE q.kind = 'session' AND q.status <> 'duplicate' AND q.duplicate_of IS NULL
      AND coalesce(q.meta->>'source_uri', '') NOT LIKE 'doc:%%'
      AND NOT EXISTS (SELECT 1 FROM said_rows r WHERE r.queue_id = q.id)
"""


def require_on() -> None:
    """Refuse, in one plain sentence, where the owner did not switch it on."""
    if not settings.kb_said:
        raise InvalidOperation(
            "the search in conversations is switched off on this server (KB_SAID)"
        )


def unread(conn: psycopg.Connection, limit: int = 4, after: int = 0) -> list[Row]:
    """The next rows to cut, the oldest first. A row holds up to 1 MB, so ask for few."""
    scope.require_owner("cutting conversations")
    rows = conn.execute(
        "SELECT q.id, q.project, q.content, q.meta->>'source_uri', q.created_at"
        f"{_WAITING} AND q.id > %s ORDER BY q.id LIMIT %s",
        (after, limit),
    ).fetchall()
    return [Row(*row) for row in rows]


def last_words(conn: psycopg.Connection, project: str, session_id: str, before: datetime) -> str:
    """What was said last in this session up to that moment, as far as it is stored.

    The name of a session counts only within its project, here and everywhere below: a chat may
    choose any name, and the words of one project must not stand in front of another's."""
    row = conn.execute(
        "SELECT text FROM said_passages WHERE session_id = %s AND project = %s AND said_at <= %s "
        "ORDER BY said_at DESC, id DESC LIMIT 1",
        (session_id, project, before),
    ).fetchone()
    return row[0] if row else ""


def store_passages(
    conn: psycopg.Connection, row: Row, session_id: str, pieces: Sequence[Piece] | None
) -> bool:
    """Store what was said in ``row``, and that it is cut, in one transaction. False: another
    process was faster, and nothing is stored twice. ``None`` for a row that cannot be cut.

    A session that was sent again in other pieces brings the same words at the same time once
    more; they stay out."""
    with conn.transaction():
        mine = conn.execute(
            "INSERT INTO said_rows (queue_id) VALUES (%s) ON CONFLICT DO NOTHING", (row.id,)
        ).rowcount
        if not mine or pieces is None:
            return bool(mine)
        columns = [list(column) for column in zip(*pieces, strict=True)] or [[], [], [], []]
        stored = conn.execute(
            "INSERT INTO said_passages "
            "(queue_id, project, session_id, said_at, speaker, text, lead_in) "
            "SELECT %s, %s, %s, p.said_at, p.speaker, p.text, p.lead_in "
            "FROM unnest(%s::timestamptz[], %s::text[], %s::text[], %s::text[]) "
            "WITH ORDINALITY AS p(said_at, speaker, text, lead_in, n) "
            "WHERE NOT EXISTS (SELECT 1 FROM said_passages s WHERE s.session_id = %s "
            "AND s.project = %s AND s.said_at = p.said_at AND s.speaker = p.speaker "
            "AND s.text = p.text) ORDER BY p.n",
            (row.id, row.project, session_id, *columns, session_id, row.project),
        ).rowcount
        conn.execute("UPDATE said_rows SET passages = %s WHERE queue_id = %s", (stored, row.id))
    return True


def status() -> Status:
    """How many rows are cut, how many wait, and what the passages take."""
    scope.require_owner("the state of the conversations")
    with connect() as conn:
        cut, failed, passages = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE passages IS NULL), "
            "coalesce(sum(passages), 0) FROM said_rows"
        ).fetchone()
        waiting = conn.execute(f"SELECT count(*){_WAITING}").fetchone()[0]
        size = conn.execute(
            "SELECT pg_total_relation_size('said_passages') + pg_total_relation_size('said_rows')"
        ).fetchone()[0]
    return Status(cut, failed, waiting, passages, size)


def analyze() -> None:
    """Count the words anew. A search leaves out the ones that stand nearly everywhere, and
    knows them only from this."""
    scope.require_owner("cutting conversations")
    with transaction() as conn:
        conn.execute("ANALYZE said_passages")


def clear_passages() -> None:
    """Empty both tables. They hold copies only: the queue keeps every word, and the next
    building starts from the first row."""
    scope.require_owner("emptying the conversations")
    with transaction() as conn:
        conn.execute("TRUNCATE said_passages, said_rows")
