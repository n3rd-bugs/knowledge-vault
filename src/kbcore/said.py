"""kbcore.said — what was said in past conversations, for the owner alone (PLAN.md §5.4).

``ingest_queue`` keeps every transcript, but as JSON between tool output, where no search finds
a sentence. :mod:`kbworker.said_build` cuts the words out of it into passages (migration 028),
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

from kbcore import read_mask, scope, search_words, tool_calls, typed_login
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.models import SaidPassage
from kbcore.session_records import PERSON

#: Whose words stand in a row of plain text, where no record says it.
UNKNOWN = "unknown"
# A word that stands in more than this share of the passages tells none from another ("the").
# Of the other words that the statistics know, so many are looked up.
COMMON_SHARE, COMMON_WORDS = 0.10, 12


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
# The fields of a SaidPassage, in their order.
_PASSAGE = "s.id, s.project, s.session_id, s.said_at, s.speaker, s.lead_in, s.text"


def require_on() -> None:
    """Refuse, in one plain sentence, where the owner did not switch it on."""
    if not settings.kb_said:
        raise InvalidOperation(
            "the search in conversations is switched off on this server (KB_SAID)"
        )


def _reader_wall(column: str = "s.project") -> tuple[str, dict[str, object]]:
    """Who may read passages, and which: the owner alone, and what the instance may show."""
    scope.require_owner("the search in conversations")
    wall, values = scope.project_predicate_named(column)
    require_on()
    return wall or "TRUE", values


def waiting(project: str | None) -> tuple[int, datetime | None]:
    """Count before the search so a piece cut during it cannot leave a miss without a warning."""
    wall, values = _reader_wall("q.project")
    with connect() as conn:
        return conn.execute(
            f"SELECT count(*), min(q.created_at){_WAITING} AND {wall} "
            "AND (%(project)s::text IS NULL OR q.project = %(project)s)",
            values | {"project": project},
        ).fetchone()


@read_mask.masked
def search(
    query: str,
    project: str | None = None,
    k: int = 3,
    before: datetime | None = None,
    count: bool = True,
) -> list[SaidPassage]:
    """The ``k`` passages that hold the most telling words of ``query``, each of another session.

    A session is one hit, its best passage: a compaction writes the same story again and again.
    A summary stands behind real words that hold the same, and of equals the newest comes first.
    For the trial (eval/said_trial.py): ``before`` keeps to what the KB had received by then, and
    ``count=False`` keeps the call out of ``kb tools``."""
    wall, values = _reader_wall()
    values |= {"project": project, "before": before}
    once: dict[tuple[str, str], SaidPassage] = {}  # the same prompt can open a hundred sessions
    with connect() as conn, conn.cursor(name="said") as rows:
        words, read_as = _words(conn, query)
        rows.execute(
            f"""
            WITH w AS MATERIALIZED (
                SELECT ord, {read_as} AS q
                FROM unnest(%(words)s::text[]) WITH ORDINALITY AS u(t, ord)
            ),
            hit AS MATERIALIZED (
                SELECT s.id, s.project, s.session_id, s.said_at, s.speaker, w.ord
                FROM w JOIN said_passages s ON s.tsv @@ w.q
                WHERE {wall}
                      AND (%(project)s::text IS NULL OR s.project = %(project)s)
                      AND (%(before)s::timestamptz IS NULL OR s.queue_id IN (
                               SELECT id FROM ingest_queue WHERE created_at < %(before)s))
            ),
            worth AS MATERIALIZED (
                SELECT ord, ln(1 + (SELECT sum(passages) FROM said_rows)::float8 / count(*)) AS w
                FROM hit GROUP BY ord
            ),
            -- rounded, because a sum of floats depends on their order and equals must be equal
            scored AS MATERIALIZED (
                SELECT hit.id, hit.project, hit.session_id, hit.said_at,
                       hit.speaker = 'summary' AS retold, count(*) AS words,
                       round(sum(worth.w)::numeric, 6) AS weight
                FROM hit JOIN worth USING (ord)
                GROUP BY hit.id, hit.project, hit.session_id, hit.said_at, hit.speaker
            ),
            best AS (
                SELECT DISTINCT ON (project, session_id) * FROM scored
                -- One word is enough only where no passage holds two of them.
                WHERE words >= least(2, (SELECT max(words) FROM scored))
                ORDER BY project, session_id, weight DESC, retold, said_at DESC, id DESC
            )
            SELECT {_PASSAGE}
            FROM best JOIN said_passages s ON s.id = best.id
            ORDER BY best.weight DESC, best.retold, best.said_at DESC, best.id DESC
            """,
            values | {"words": words},
        )
        for row in rows:  # on the server lie as many as there are sessions, so it hands out some
            passage = _passage(row)
            once.setdefault((passage.lead_in, passage.text), passage)
            if len(once) == k:
                break
    if count:
        tool_calls.note("said.search", failed=not once)
    return list(once.values())


def _words(conn: psycopg.Connection, query: str) -> tuple[list[str], str]:
    """What to look up, and the SQL that reads one entry ``t`` of it.

    As in the word search of the notes: prose is a list of words, and a query with a double
    quote or an upper-case OR is one expression."""
    if search_words.is_expression(query):
        return [search_words.strict_query(query)], "websearch_to_tsquery('simple', t)"
    lexemes = [
        row[0]
        for row in conn.execute(
            "SELECT unnest(tsvector_to_array(to_tsvector('simple', %s)))", (query,)
        ).fetchall()
    ]
    common = search_words.common_words(conn, lexemes, "said_passages")
    telling = [word for word in lexemes if common.get(word, 0.0) <= COMMON_SHARE]
    if telling:
        words = search_words.rarest(telling, common, COMMON_WORDS)
    else:
        words = search_words.rarest(lexemes, common, 3)  # "what is it": still an answer
    return words, search_words.LEXEME_QUERY


def _passage(row: tuple) -> SaidPassage:
    return SaidPassage(**dict(zip(SaidPassage.model_fields, row, strict=True)))


@read_mask.masked
def around(passage_id: int, n: int = 3) -> list[SaidPassage]:
    """That passage with the ``n`` before and the ``n`` after it in its session, in order."""
    wall, values = _reader_wall()
    same = "s.session_id = a.session_id AND s.project = a.project AND (s.said_at, s.id)"
    with connect() as conn:
        rows = conn.execute(
            f"""
            WITH a AS (SELECT * FROM said_passages s WHERE s.id = %(id)s AND {wall})
            (SELECT {_PASSAGE} FROM a JOIN said_passages s ON {same} < (a.said_at, a.id)
             ORDER BY s.said_at DESC, s.id DESC LIMIT %(n)s)
            UNION ALL
            (SELECT {_PASSAGE} FROM a JOIN said_passages s ON {same} >= (a.said_at, a.id)
             ORDER BY s.said_at, s.id LIMIT %(n)s + 1)
            ORDER BY said_at, id
            """,
            values | {"id": passage_id, "n": n},
        ).fetchall()
    tool_calls.note("said.around", failed=not rows)
    if not rows:
        raise NotFound(f"passage {passage_id} does not exist")
    return [_passage(row) for row in rows]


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
        "SELECT text, speaker FROM said_passages "
        "WHERE session_id = %s AND project = %s AND said_at <= %s "
        "ORDER BY said_at DESC, id DESC LIMIT 1",
        (session_id, project, before),
    ).fetchone()
    if not row:
        return ""
    # A stored passage may predate today's login rules.
    return typed_login.prompt(row[0]) if row[1] == PERSON else row[0]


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
        # Compared here: where thousands were said in the same moment, the INSERT took minutes.
        there = conn.execute(
            "SELECT said_at, speaker, text FROM said_passages "
            "WHERE session_id = %s AND project = %s AND said_at = ANY(%s)",
            (session_id, row.project, list({piece.said_at for piece in pieces})),
        )
        known = set(there.fetchall())
        new = [piece for piece in pieces if piece[:3] not in known]
        conn.cursor().executemany(
            "INSERT INTO said_passages "
            "(queue_id, project, session_id, said_at, speaker, text, lead_in) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [(row.id, row.project, session_id, *piece) for piece in new],
        )
        conn.execute("UPDATE said_rows SET passages = %s WHERE queue_id = %s", (len(new), row.id))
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
