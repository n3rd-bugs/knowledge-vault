"""Owner-only, read-only activity signals for live token principals."""

from datetime import UTC, datetime, timedelta

import psycopg
from pydantic import BaseModel

from kbcore import scope
from kbcore.db import connect

DEFAULT_DAYS = 60


class Activity(BaseModel):
    name: str
    last_seen: datetime | None


def last_seen(conn: psycopg.Connection) -> dict[str, datetime | None]:
    """Each live token's latest sign of use, with no time floor: its searches and reads
    (access_log), its queued transcripts (ingest_queue meta submitted_by) and the mailboxes
    of its machine, labelled session boxes included (mail_boxes <project>/<machine>[/label]).
    A manifest fetch or a search that logged nothing leaves no trace, so "never used" is a
    hint for the owner, not proof."""
    scope.require_owner("principal activity")
    rows = conn.execute(
        """SELECT p.name, GREATEST(a.seen, q.seen, b.last_seen_at)
           FROM principals p
           LEFT JOIN (SELECT principal, max(ts) AS seen FROM access_log GROUP BY principal) a
             ON a.principal = p.name
           LEFT JOIN (SELECT meta->>'submitted_by' AS name, max(created_at) AS seen
                      FROM ingest_queue GROUP BY meta->>'submitted_by') q ON q.name = p.name
           LEFT JOIN (SELECT split_part(address, '/', 1) || '@' || split_part(address, '/', 2)
                             AS name, max(last_seen_at) AS last_seen_at
                      FROM mail_boxes GROUP BY 1) b ON b.name = p.name
           WHERE p.kind = 'token' AND p.revoked_at IS NULL
             AND (p.expires_at IS NULL OR p.expires_at > now())"""
    ).fetchall()
    return dict(rows)


def is_dormant(seen: datetime | None, *, days: int = DEFAULT_DAYS) -> bool:
    """A missing signal or one older than the cutoff is dormant."""
    return seen is None or seen < datetime.now(UTC) - timedelta(days=days)


def dormant(days: int = DEFAULT_DAYS) -> list[Activity]:
    """List dormant live machine tokens, never-used first, then oldest first."""
    scope.require_owner("principal activity")
    if days < 0:
        raise ValueError("days must be non-negative")
    with connect() as conn:
        activity = last_seen(conn)
    rows = [
        Activity(name=name, last_seen=seen)
        for name, seen in activity.items()
        if "@" in name and is_dormant(seen, days=days)
    ]
    return sorted(
        rows,
        key=lambda row: (
            row.last_seen is not None,
            row.last_seen or datetime.min.replace(tzinfo=UTC),
            row.name,
        ),
    )
