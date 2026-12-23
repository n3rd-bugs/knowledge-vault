"""Which notes triage asks about first, and what it is told about them.

23,000 notes wait for a verdict and a weekday batch is 300. Oldest-first alone reached a note
that the second judge had called unsupported, or one that sessions were being shown, only
after months. Real DB (kb_test); the models are mocked.
"""

from __future__ import annotations

import pytest

from kbcore import db, llm, review_triage, triage_rest
from kbcore.config import settings
from kbcore.ingest import ingest
from kbcore.items import get_item
from kbcore.review import queue_review
from kbcore.search_rank import COLLAPSE_PARITY_SUFFIX
from kbcore.triage_sql import JUDGE_DOUBTED

pytestmark = pytest.mark.usefixtures("kb")

KEEP = '{"action": "keep", "dup_of": null, "rationale": "durable"}'


def _row(tag: str, *, verified_by: str = "primary-source") -> tuple[int, int]:
    """One extracted note and its open review row."""
    item = ingest(
        "acme",
        "note",
        f"note {tag}",
        f"body {tag}",
        trust="unverified",
        uri=tag,
        meta={"extraction_pipeline": {"verified_by": verified_by}},
    )
    return item, queue_review(item, "unverified_extraction", {})


def _shown(item: int, days_ago: int, tool: str = "rest.search") -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO access_log (item_id, tool, ts) "
            "VALUES (%s, %s, now() - make_interval(days => %s))",
            (item, tool, days_ago),
        )


def _order(limit: int = 50) -> list[int]:
    return [r["queue_id"] for r in review_triage.pending_triage(limit)]


def test_doubted_notes_come_first_then_shown_ones_then_the_oldest():
    _old, q_old = _row("old")
    today, q_today = _row("today")
    _next, q_next = _row("next oldest")
    month, q_month = _row("a month ago")
    _doubt, q_doubt = _row("doubted", verified_by=JUDGE_DOUBTED)
    _shown(month, 30)
    _shown(today, 40)
    _shown(today, 0)
    assert _order() == [q_doubt, q_today, q_month, q_old, q_next]


def test_a_copy_that_search_folded_away_was_not_shown():
    _old, q_old = _row("old")
    copy, q_copy = _row("copy")
    _shown(copy, 0, tool=f"mcp.kb_search{COLLAPSE_PARITY_SUFFIX}")
    assert _order() == [q_old, q_copy]


def test_many_doubted_notes_leave_half_of_the_batch_to_the_others():
    """They could fill every weekday batch, and the others would never get a verdict."""
    _old, q_old = _row("old")
    seen, q_seen = _row("seen")
    _shown(seen, 1)
    doubted = [_row(f"doubted {i}", verified_by=JUDGE_DOUBTED)[1] for i in range(4)]
    assert _order(4) == [*doubted[:2], q_seen, q_old]
    assert _order(1) == doubted[:1]
    assert _order(6) == [*doubted[:3], q_seen, q_old, doubted[3]]


def test_a_retry_comes_last_also_for_a_doubted_note():
    _doubt, q_doubt = _row("doubted", verified_by=JUDGE_DOUBTED)
    _old, q_old = _row("old")
    triage_rest.rest_failed_triage(q_doubt)
    with db.transaction() as conn:  # a week later
        conn.execute(
            "UPDATE review_queue SET detail = jsonb_set(detail, '{triage_failed,at_epoch}', '1') "
            "WHERE id = %s",
            (q_doubt,),
        )
    assert _order() == [q_old, q_doubt]


def test_triage_is_told_what_the_second_judge_said_and_still_decides(monkeypatch):
    doubt, _q = _row("doubted", verified_by=JUDGE_DOUBTED)
    seen, _q = _row("backed", verified_by="secondary-judge")
    _shown(seen, 1)
    prompts: list[str] = []

    def chat(messages, **kw):
        prompts.append(messages[1]["content"])
        return KEEP

    monkeypatch.setattr(llm, "_chat", chat)
    assert review_triage.run_triage(50) == 2
    said = "A second model read the session transcript and found no support for this item's claim."
    assert [said in p for p in prompts] == [True, False]
    assert get_item(doubt).status == "active", "a doubt hides nothing and rejects nothing"
    assert triage_rest.take_counts() == {"doubted": 1, "shown": 1}  # for the run report


def test_the_judges_doubt_reaches_the_queue_from_the_extraction(monkeypatch):
    """Both ends together: what kbworker.judging writes is what the queue looks for."""
    from kbworker import ensemble, sessions

    monkeypatch.setattr(settings, "kb_extract_model", "prime")
    monkeypatch.setattr(settings, "kb_extract_ensemble", "extra")
    monkeypatch.setattr(settings, "kb_ensemble_secondary_judge", "second")
    text = "The worker restarts every night at three and the queue is read after it."
    found = [
        {"type": "note", "title": t, "body": f"{t}: {b}", "quote": q, "tags": []}
        for t, b, q in (
            ("restart", "the worker restarts at three", "restarts every night at three"),
            ("queue", "the queue is read after the restart", "the queue is read after it"),
        )
    ]
    monkeypatch.setattr(
        llm, "extract_items", lambda text, *, model, keep_alive=None: found * (model == "prime")
    )
    monkeypatch.setattr(
        llm, "verify_item", lambda title, *a, **kw: {"supported": title == "restart", "reason": ""}
    )
    report = ensemble.run_ensemble(text, "acme", "test://doubt")
    assert sessions.ingest_ensemble_report(report, text) == (2, 0)
    rows = review_triage.pending_triage(50)
    assert [(r["item"]["title"], r["item"]["doubted"]) for r in rows] == [
        ("queue", True),
        ("restart", False),
    ]
