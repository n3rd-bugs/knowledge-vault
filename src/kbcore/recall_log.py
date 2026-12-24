"""kbcore.recall_log — what the KB itself knows about the notes that its hooks showed.

For the count by hand (``kb eval help-draw``, PLAN.md §8): the stored transcripts, the log of
the searches and the newest notes. Everything is read on a connection that Postgres itself
holds to READ ONLY. ``until`` is exclusive everywhere.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from kbcore import read_mask, scope
from kbcore.bench_pairs import _read_only
from kbcore.models import CodeRef
from kbcore.render import one_line
from kbcore.scrub import scrub
from kbcore.summary_need import HOOK_TOOLS

#: How a search of the session hooks is logged: over REST, and, where they reach the KB in
#: another way, by the command line or over MCP. The row of a folded twin has a suffix behind
#: the name (search_rank.COLLAPSE_PARITY_SUFFIX) and is none of these: no hook printed it.
TOOLS = (*HOOK_TOOLS, "cli.search", "mcp.kb_search")
#: A transcript is sent at a compaction or at the end of its session, often a day later.
SENT_LATER_DAYS = 2
#: So much of a new note is read. Its credentials are hidden before it is cut to this length.
BODY_CHARS = 3_000


@dataclass(frozen=True)
class Piece:
    """One stored piece of a transcript, without its content."""

    id: int
    uri: str  # "session:<id of the session>"
    project: str


@dataclass(frozen=True)
class Asked:
    """One search in the log, with the notes that it found, the best first."""

    at: datetime
    query: str
    ids: tuple[int, ...]
    titles: tuple[str, ...]
    written: tuple[date, ...]


def pieces(since: datetime, until: datetime) -> list[Piece]:
    """The pieces that can hold a record of this period, those of a session one after another."""
    scope.require_owner("reading stored transcripts")
    with _read_only() as conn:
        rows = conn.execute(
            "SELECT id, btrim(meta->>'source_uri') AS uri, project FROM ingest_queue"
            " WHERE kind = 'session' AND status <> 'duplicate'"
            " AND btrim(meta->>'source_uri') LIKE 'session:%%'"
            " AND created_at >= %s AND created_at < %s + make_interval(days => %s)"
            " ORDER BY uri, id",
            (since, until, SENT_LATER_DAYS),
        ).fetchall()
    return [Piece(*row) for row in rows]


def contents(wanted: Iterable[Piece]) -> Iterator[tuple[str, str]]:
    """Project and content of each piece, one at a time: a session can have hundreds of MB."""
    scope.require_owner("reading stored transcripts")
    with _read_only() as conn:
        for piece in wanted:
            row = conn.execute(
                "SELECT content FROM ingest_queue WHERE id = %s", (piece.id,)
            ).fetchone()
            if row:
                yield piece.project, row[0]


def asked(since: datetime, until: datetime) -> list[Asked]:
    """The searches that a hook may have asked, the oldest first.

    ``search._log_access`` writes the rows of one search in one transaction, so they share
    their time and stand in the order of the hits. A note counts whatever its status is today.
    The titles are scrubbed, as they were in the transcript when it was stored.
    """
    scope.require_owner("reading the log of the searches")
    with _read_only() as conn:
        rows = conn.execute(
            "SELECT ts, query, array_agg(item_id ORDER BY id) FROM access_log"
            " WHERE ts >= %s AND ts < %s AND tool = ANY(%s) AND query IS NOT NULL"
            " GROUP BY ts, query, principal, tool ORDER BY ts",
            (since, until, list(TOOLS)),
        ).fetchall()
        notes = conn.execute(
            "SELECT id, title, created_at FROM items WHERE id = ANY(%s)",
            (sorted({item for _, _, ids in rows for item in ids}),),
        ).fetchall()
    titles = {i: one_line(scrub(title)[0]) for i, title, _ in notes}
    days = {i: at.astimezone(UTC).date() for i, _, at in notes}
    return [
        Asked(at, query, tuple(ids), tuple(titles[i] for i in ids), tuple(days[i] for i in ids))
        for at, query, ids in rows
    ]


@read_mask.masked
def new_notes(since: datetime, until: datetime, limit: int) -> list[dict[str, Any]]:
    """Notes of this time that nobody has confirmed yet, in the order of the hash of their
    number: it says nothing about them, and it is the same at every call."""
    scope.require_owner("reading the notes of every project")
    room = BODY_CHARS + read_mask.MARGIN
    with _read_only() as conn:
        rows = conn.execute(
            "SELECT i.id, i.type, i.project, i.created_at, i.title, left(i.body, %s), i.tags,"
            " i.meta->'code_ref' FROM items i JOIN sources s ON s.id = i.source_id"
            " WHERE i.status = 'active' AND s.trust = 'unverified'"
            " AND i.type NOT IN ('summary', 'report') AND i.created_at >= %s AND i.created_at < %s"
            " ORDER BY md5(i.id::text) LIMIT %s",
            (room, since, until, limit),
        ).fetchall()
    return [
        {
            "id": i,
            "type": kind,
            "project": project,
            "day": f"{at.astimezone(UTC):%Y-%m-%d}",
            "title": title,
            # Where it was cut, half a credential could stand: that word goes.
            "body": body if len(body) < room else (body.rsplit(None, 1) or [""])[0],
            "tags": list(tags),
            "anchor": CodeRef(**ref).render() if ref else "",
        }
        for i, kind, project, at, title, body, tags, ref in rows
    ]
