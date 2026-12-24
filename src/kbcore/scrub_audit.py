"""kbcore.scrub_audit — which stored rows still hold a credential (owner, read-only).

Rules join the list long after the first text was stored, and nothing stored is ever written
again (invariants 1 and 5). So a new rule raises a question that only a count can answer: how
much of it is there, and where? The answer names the store, the rule and the row ids. It never
holds the value nor the text around it, so it can be pasted into a chat.

A row is a hit when today's scrub would still change it. The queue table holds gigabytes, so
rows are read a page at a time, each page in a short transaction of its own.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import psycopg

from kbcore import scope
from kbcore.db import connect
from kbcore.errors import InvalidOperation
from kbcore.scrub import scrub
from kbcore.scrub_rules import NEXT_TEXT

PAGE = 500
QUEUE_PAGE = 8  # rows of up to 1 MB each


@dataclass(frozen=True)
class Store:
    """A table that holds somebody's words: which columns, and which one says when."""

    name: str
    columns: str
    at: str
    page: int = PAGE
    source: str = ""  # what to select from, when it is not the table itself
    shown_id: str = "id"


# Also what was stored without a scrub until now (supersede_reason, deep_search_jobs), and the
# searches that are logged. A chunk is named by its item, because that is what `kb get` takes,
# a project by its name and a session by its number, which is the sender's own text.
STORES: tuple[Store, ...] = (
    Store("items", "title, body, tags::text, supersede_reason, meta::text", "created_at"),
    Store(
        "chunks",
        "text",
        "created_at",
        source="(SELECT c.id, c.item_id, c.text, i.created_at FROM chunks c "
        "JOIN items i ON i.id = c.item_id) AS c",
        shown_id="item_id",
    ),
    Store("sources", "uri", "ingested_at"),
    Store("review_queue", "detail::text", "created_at"),
    Store("ingest_queue", "content, meta::text, error", "created_at", page=QUEUE_PAGE),
    Store("mail_messages", "subject, body", "created_at"),
    Store("mail_posts", "subject, body", "created_at"),
    Store("deep_search_jobs", "question, result::text", "requested_at"),
    Store("access_log", "query", "ts"),
    Store("search_misses", "query", "at"),
    Store(
        "projects",
        "description",
        "now()",  # nobody knows when a description was changed, so `--days` reads them all
        source="(SELECT row_number() OVER (ORDER BY name) AS id, * FROM projects) AS p",
        shown_id="name",
    ),
    Store("said_passages", "lead_in, text", "said_at"),
    Store(
        "session_states",
        "title, first_words, answer, asks",
        "last_at",
        source="(SELECT row_number() OVER (ORDER BY project, session) AS id, "
        "regexp_replace(session, '[^ -~]', '?', 'g') AS number, * FROM session_states) AS s",
        shown_id="number",
    ),
)
STORE_NAMES = tuple(store.name for store in STORES)


@dataclass
class StoreReport:
    """What one store holds: the rows read, and per rule the hits and the ids of their rows."""

    store: str
    rows: int = 0
    hits: dict[str, int] = field(default_factory=dict)
    ids: dict[str, list[int | str]] = field(default_factory=dict)


def audit(days: int | None = None, stores: Iterable[str] = ()) -> Iterator[StoreReport]:
    """Read every store (or only ``stores``) and yield its report when it is done.

    ``days`` limits it to the rows of the last so many days. Nothing is written: the
    transactions are read-only, so the database itself would refuse.
    """
    scope.require_owner("the secret audit")
    wanted = set(stores) or set(STORE_NAMES)
    if unknown := wanted - set(STORE_NAMES):
        raise InvalidOperation(
            f"unknown store {', '.join(sorted(unknown))}; one of {', '.join(STORE_NAMES)}"
        )
    if days is not None and days < 1:
        raise InvalidOperation("the number of days must be 1 or more")
    since = None if days is None else datetime.now(UTC) - timedelta(days=days)
    for store in STORES:
        if store.name in wanted:
            with connect() as conn:
                conn.read_only = True
                yield _count(conn, store, since)


def _count(conn: psycopg.Connection, store: Store, since: datetime | None) -> StoreReport:
    report = StoreReport(store.name)
    for page in _pages(conn, store, since):
        report.rows += len(page)
        texts = [
            (shown_id, NEXT_TEXT.join(filter(None, columns))) for _, shown_id, *columns in page
        ]
        if not scrub(NEXT_TEXT.join(text for _, text in texts))[1]:
            continue  # nearly every page: one scan for all its rows
        for shown_id, text in texts:
            for label, n in scrub(text)[1].items():
                report.hits[label] = report.hits.get(label, 0) + n
                ids = report.ids.setdefault(label, [])
                if shown_id not in ids[-1:]:
                    ids.append(shown_id)
    return report


def _pages(conn: psycopg.Connection, store: Store, since: datetime | None) -> Iterator[list[tuple]]:
    sql = (
        f"SELECT id, {store.shown_id}, {store.columns} FROM {store.source or store.name} "  # noqa: S608 — constants of STORES
        f"WHERE id > %(after)s AND (%(since)s::timestamptz IS NULL OR {store.at} >= %(since)s) "
        "ORDER BY id LIMIT %(page)s"
    )
    after = 0
    while True:
        with conn.transaction():
            rows = conn.execute(
                sql, {"after": after, "since": since, "page": store.page}
            ).fetchall()
        if not rows:
            return
        after = rows[-1][0]
        yield rows
