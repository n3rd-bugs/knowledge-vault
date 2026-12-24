"""kbcore.answers — what was answered in Claude Code's question dialogs, and the notes of it.

A dialog comes back as one record of a transcript (:mod:`kbcore.session_records`), so its
answers lie in the queue as soon as a session is sent. All SQL about them is here;
:mod:`kbworker.answers` decides what an answer says and whether it is worth a note.

The note is an ordinary ``unverified`` item with its literal quote. ``meta.said_by`` marks it as
the owner's own words: no verdict of a model may fold or retire it (:mod:`kbcore.lead_pairs`,
:mod:`kbcore.review_triage`), and no correction inherits the mark
(:func:`kbcore.supersede.inherited`). It has no row in the review queue, so it waits for nobody.
Whoever reads it is told whose words it holds (:mod:`kbcore.badge`).

WHAT THE MARK PROVES: from which machine the answer came. No client can write the meta of an item,
but whoever holds the token of a machine can send a transcript with a dialog that never was. That
nobody else works at the machines in ``KB_ANSWER_MACHINES`` is the owner's own statement, and only
the owner, or a code that the owner made, gives a token such a name
(:func:`kbcore.project_tokens.refuse_owners_machine`).
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import NamedTuple

import psycopg

from kbcore import scope
from kbcore.badge import OWNER
from kbcore.config import settings
from kbcore.db import connect, fail_fast, transaction
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest_in
from kbcore.items import archive_item
from kbcore.supersede import supersede

#: Stands in every record of an answered dialog. In a text that only quotes one the marks are
#: escaped, so hardly any other line is fetched.
_ANSWERS = '"answers":'
NEWER = "auto: a newer answer to the same question"
NEWER_WITHOUT = "auto: a newer answer to the same question, which has no note"
_NOTES = "the notes of answers"  # what only the owner may list and make
_HINT = (
    "[KB] Before you ask your user to decide something, look for an earlier answer: kb_search "
    "with your project and type decision. It tells what was decided then and approves nothing new."
)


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
    title: str = ""  # these two only when it is
    body: str = ""
    key: str = ""  # the same for the same question with the same options


class Note(NamedTuple):
    """What became of the note of an answer."""

    item_id: int
    status: str
    replaced_by: int | None


def newest_id() -> int:
    """The highest number in the queue; 0 while it is empty."""
    with connect() as conn:
        return conn.execute("SELECT coalesce(max(id), 0) FROM ingest_queue").fetchone()[0]


def first_id(days: int) -> int:
    """The lowest number of a queue row that came in within the last ``days`` days; without one,
    a number behind all that are there."""
    with connect() as conn:
        return conn.execute(
            """
            SELECT coalesce(
                       min(id) FILTER (WHERE created_at >= now() - make_interval(days => %s)),
                       max(id) + 1,
                       1)
              FROM ingest_queue
            """,
            (days,),
        ).fetchone()[0]


def queued(after: int, upto: int) -> list[Row]:
    """The lines with a dialog in the queue rows behind ``after``, up to ``upto``. A row can hold
    a megabyte, so Postgres picks the lines. A document that was sent in to be read (doc://...) is
    left out: its words are anybody's, whoever sent it."""
    scope.require_owner("the answers in the queue")
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT q.id, q.project, q.created_at, coalesce(q.meta->>'submitted_by', ''), l.line
              FROM ingest_queue q
             CROSS JOIN LATERAL string_to_table(q.content, E'\\n') WITH ORDINALITY AS l(line, n)
             WHERE q.id > %(after)s AND q.id <= %(upto)s AND q.kind = 'session'
               AND coalesce(q.meta->>'source_uri', '') NOT LIKE 'doc:%%'
               AND strpos(q.content, %(mark)s) > 0 AND strpos(l.line, %(mark)s) > 0
             ORDER BY q.id, l.n
            """,
            {"after": after, "upto": upto, "mark": _ANSWERS},
        ).fetchall()
    return [Row(*row) for row in rows]


def store(answer: Answer) -> int | None:
    """Make a note of ``answer``; None if there is one of it already, in whatever project. The
    same question with the same options, asked again in the same project, has one answer in use:
    the latest, in whatever order they arrive."""
    scope.require_owner(_NOTES)
    if answer.no_note or not answer.uri:
        raise InvalidOperation(f"an answer that is not worth a note: {answer.no_note}")
    meta = {
        "quote": answer.quote,
        "said_by": OWNER,
        "dialog": {"key": answer.key, "queue_id": answer.queue_id},
    }
    with fail_fast(), transaction() as conn:
        if conn.execute(
            "SELECT 1 FROM sources WHERE kind = 'session' AND uri = %s LIMIT 1", (answer.uri,)
        ).fetchone():
            return None
        note = ingest_in(
            conn,
            answer.project,
            "decision",
            answer.title,
            answer.body,
            kind="session",
            uri=answer.uri,
            trust="unverified",
            meta=meta,
            valid_from=answer.given_at,
        )
        if note is not None:
            _leave_the_latest(conn, note, answer)
    return note


def _leave_the_latest(conn: psycopg.Connection, note: int, answer: Answer) -> None:
    """Close the earlier answers to the question of ``answer``, or its own new note if a later
    one is there. A confirmed answer is never closed."""
    others = conn.execute(
        """
        SELECT i.id, i.valid_from, s.trust = 'verified'
          FROM items i JOIN sources s ON s.id = i.source_id
         WHERE i.project = %s AND i.status = 'active' AND i.type = 'decision' AND i.id <> %s
           AND i.meta->>'said_by' = %s AND i.meta->'dialog'->>'key' = %s
         ORDER BY i.valid_from DESC, i.id DESC
        """,
        (answer.project, note, OWNER, answer.key),
    ).fetchall()
    if others and others[0][1] > answer.given_at:
        supersede(note, new_item_id=others[0][0], reason=NEWER, conn=conn)
        return
    for other, _given_at, confirmed in others:
        if not confirmed:
            supersede(other, new_item_id=note, reason=NEWER, conn=conn)


def close_earlier(answer: Answer) -> int:
    """Archive the earlier answers to the question of ``answer``, which gets no note itself: they
    are not the owner's last word any more. A confirmed one stays. Returns how many."""
    scope.require_owner(_NOTES)
    with fail_fast():
        with connect() as conn:
            earlier = conn.execute(
                """
                SELECT i.id FROM items i JOIN sources s ON s.id = i.source_id
                 WHERE i.project = %s AND i.status = 'active' AND i.type = 'decision'
                   AND i.meta->>'said_by' = %s AND i.meta->'dialog'->>'key' = %s
                   AND i.valid_from < %s AND s.trust <> 'verified'
                """,
                (answer.project, OWNER, answer.key, answer.given_at),
            ).fetchall()
        return sum(archive_item(note, reason=NEWER_WITHOUT) for (note,) in earlier)


def notes(uris: Collection[str]) -> dict[str, Note]:
    """The notes that were made of the answers with these addresses."""
    scope.require_owner(_NOTES)
    with connect() as conn:
        rows = conn.execute(
            "SELECT s.uri, i.id, i.status, i.superseded_by "
            "FROM sources s JOIN items i ON i.source_id = s.id "
            "WHERE s.kind = 'session' AND s.uri = ANY(%s) ORDER BY i.id",
            (list(uris),),
        ).fetchall()
    return {uri: Note(*note) for uri, *note in rows}


def hint(project: str) -> str:
    """What a session of ``project`` is told at its start (kbrest.mail_note): that there are
    such notes. Empty in a project without any, and for a caller who may not read it."""
    if not settings.answer_machines:
        return ""
    seen, params = scope.project_predicate_named("project")
    with connect() as conn:
        found = conn.execute(
            "SELECT 1 FROM items WHERE project = %(project)s AND status = 'active' "
            f"AND type = 'decision' AND meta->>'said_by' = %(owner)s AND {seen or 'TRUE'} LIMIT 1",
            {**params, "project": project, "owner": OWNER},
        ).fetchone()
    return _HINT if found else ""


def ids(project: str | None = None) -> list[int]:
    """The numbers of all such notes that are in use."""
    scope.require_owner(_NOTES)
    with connect() as conn:
        rows = conn.execute(
            "SELECT id FROM items WHERE status = 'active' AND meta->>'said_by' = %(owner)s "
            "AND (%(project)s::text IS NULL OR project = %(project)s) ORDER BY id",
            {"owner": OWNER, "project": project},
        ).fetchall()
    return [row[0] for row in rows]
