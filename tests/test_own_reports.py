"""Search leaves out the reports that the machine writes about itself (kbcore.item_filters).

One lands every night and one every week, both verified. They hold words from all over the KB, so
they came up for questions that they do not answer; the weekly one even quoted the questions that
had found nothing. Real DB in kb_test via the `kb` fixture, reports made by their real writers.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from kbcore import consolidation, db, search_misses
from kbcore.config import settings
from kbcore.ingest import ingest
from kbcore.search import search
from kbmcp.server import kb_search
from kbworker import run_report, weekly

pytestmark = pytest.mark.usefixtures("kb")

QUESTION = "which bracket torque survives the long synthetic soak"


@pytest.fixture()
def reports(monkeypatch) -> dict[str, int]:
    """A nightly and a weekly report, after a week in which QUESTION found nothing."""
    monkeypatch.setattr(weekly.notify, "push_digest", lambda lines, **kw: True)
    search_misses.record(QUESTION, None, "mcp.kb_search")
    nightly = run_report._write_report({"queued_drained": 3})
    counts: dict = {}
    assert weekly._run(counts) is True
    return {"nightly": nightly, "weekly": counts["weekly_report_item_id"]}


def _found(query: str, **kw) -> set[int]:
    return {h.item_id for h in search(query, k=50, tool=None, **kw)}


def test_a_search_never_finds_the_nightly_or_the_weekly_report(reports):
    assert _found("consolidation report queued_drained") == set()
    assert _found("KB weekly trend report") == set()
    assert _found("weekly report", project="kb-system", include_archived=True) == set()


def test_a_search_for_reports_still_finds_them(reports):
    assert _found("consolidation report queued_drained", type="report") == set(reports.values())
    assert f"id {reports['weekly']}]" in kb_search("KB weekly trend report", type="report")


def test_every_other_report_and_the_topic_summaries_stay():
    """A summary carries the mark of the nightly report too, and other reports none at all."""
    note = ingest("kb-system", "note", "Bracket torque", "Forty newton metres.")
    summary = consolidation.create_summary("kb-system", "hw:bracket", "Bracket torque: 40.", [note])
    by_hand = ingest("kb-system", "report", "Bracket torque test", "It held.")
    deep = ingest(
        "kb-system", "report", "Deep search: bracket torque", "It is 40.", meta={"deep_search": "q"}
    )
    assert _found("bracket torque") == {note, summary, by_hand, deep}


def test_a_question_that_found_nothing_does_not_find_the_report_about_itself(reports):
    """An older weekly report has the question in its body. It must not come back as the answer,
    or the gap in the KB looks closed."""
    ingest(
        "kb-system",
        "report",
        "KB weekly report 2026-08-09",
        f"search misses (7d): 1 total; top 1:\n    1x  {QUESTION}",
        meta={"weekly_report": True},
    )
    assert _found(QUESTION) == set()
    with db.connect() as conn:
        body = conn.execute(
            "SELECT body FROM items WHERE id = %s", (reports["weekly"],)
        ).fetchone()[0]
    assert "bracket" not in body and "search misses (7d): 1 total" in body


def test_the_owner_reads_the_missed_searches_on_the_reports_page(reports, monkeypatch):
    from kbweb.server import build_app

    monkeypatch.setattr(settings, "kb_token", "kbtest-" + "0" * 32)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    client = TestClient(build_app(), base_url="https://testserver")
    client.post("/login", data={"token": "kbtest-" + "0" * 32})
    page = client.get(f"/item/{reports['weekly']}").text
    assert "most missed searches" in page and f"1× {QUESTION}" in page
    assert "most missed searches" not in client.get(f"/item/{reports['nightly']}").text
