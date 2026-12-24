"""Invented notes for the tests of the review batches (test_review_batch.py and its neighbours)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from kbcore import db, review_triage
from kbcore.ingest import ingest
from kbcore.review import queue_review


def note(
    tag: str,
    *,
    project: str = "acme",
    title: str | None = None,
    body: str | None = None,
    quote: str | None = None,
    type: str = "note",
    **meta: Any,
) -> tuple[int, int]:
    """One machine note and its open row: (item id, queue id)."""
    item_id = ingest(
        project,
        type,
        title or f"note {tag}",
        body or f"body {tag}",
        trust="unverified",
        uri=tag,
        meta={"quote": quote or f"quote {tag}", **meta},
    )
    return item_id, queue_review(item_id, "unverified_extraction", {"rejected_count": 0})


def verdict(qid: int, action: str, dup_of: int | None = None, days_old: float = 10) -> None:
    """A stored verdict of the local model, past the waiting time of the nightly automation."""
    assert review_triage.store_triage(qid, {"action": action, "dup_of": dup_of, "rationale": "t"})
    at = (datetime.now(UTC) - timedelta(days=days_old)).isoformat()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET detail = jsonb_set(detail, '{triage,at}', to_jsonb(%s::text)) "
            "WHERE id = %s",
            (at, qid),
        )


def row(qid: int) -> tuple[bool, dict[str, Any]]:
    """Whether the row is closed, and its detail."""
    with db.connect() as conn:
        found = conn.execute(
            "SELECT resolved, detail FROM review_queue WHERE id = %s", (qid,)
        ).fetchone()
    return bool(found[0]), found[1] or {}


def status(item_id: int) -> tuple[str, str]:
    """The note's status and its trust."""
    with db.connect() as conn:
        return conn.execute(
            "SELECT i.status, s.trust FROM items i JOIN sources s ON s.id = i.source_id "
            "WHERE i.id = %s",
            (item_id,),
        ).fetchone()
