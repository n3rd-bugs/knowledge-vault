"""Invented notes for the tests of the review batches (test_review_batch.py and its neighbours)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from kbcore import db, review_triage
from kbcore.config import settings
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


def shown(item_id: int, tool: str = "rest.recall", times: int = 1, days_ago: float = 1) -> None:
    """``times`` lines in access_log that ``tool`` wrote about the note."""
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO access_log (item_id, tool, ts) "
            "SELECT %s, %s, now() - make_interval(secs => %s) FROM generate_series(1, %s)",
            (item_id, tool, days_ago * 86400, times),
        )


def close_to_x(item_id: int, cosine: float, axis: int = 1) -> None:
    """Place the note at this cosine from the first axis, and away from others on ``axis``."""
    vector = [0.0] * settings.kb_embed_dim
    vector[0], vector[axis] = cosine, math.sqrt(1 - cosine**2)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE chunks SET embedding = %s::vector WHERE item_id = %s",
            ("[" + ",".join(map(str, vector)) + "]", item_id),
        )


def stamps(code: str) -> dict[int, dict[str, Any]]:
    """What the batch wrote about each of its notes: item id -> stamp, with its queue id."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT item_id, id, detail->'batches'->%s FROM review_queue "
            "WHERE detail->'batches' ? %s",
            (code, code),
        ).fetchall()
    return {item_id: {"qid": qid, **stamp} for item_id, qid, stamp in rows}


def handed_out(code: str, hours_ago: float) -> None:
    """Let the batch be that old."""
    at = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET detail = "
            "jsonb_set(detail, ARRAY['batches', %s, 'at'], to_jsonb(%s::text)) "
            "WHERE detail->'batches' ? %s",
            (code, at, code),
        )


def everything() -> list[tuple]:
    """Every note and every row, to see that something changed nothing."""
    with db.connect() as conn:
        return [
            *conn.execute(
                "SELECT i.id, i.status, i.body, i.updated_at, i.superseded_by, s.trust "
                "FROM items i LEFT JOIN sources s ON s.id = i.source_id ORDER BY i.id"
            ).fetchall(),
            *conn.execute("SELECT id, resolved, detail FROM review_queue ORDER BY id").fetchall(),
            *conn.execute("SELECT * FROM relations ORDER BY id").fetchall(),
        ]
