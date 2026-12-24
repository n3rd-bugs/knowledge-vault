"""A topic summary is written again when somebody read the last one or its notes changed a lot.

On 2026-12-23 the pass wrote 620 in three hours; of 5,457 summaries 66 had ever been opened.
Real DB in kb_test: need is derived from what is stored.
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from kbcore import consolidation, db, items, review, search
from kbcore.config import settings
from kbcore.ingest import ingest
from kbcore.search_rank import COLLAPSE_PARITY_SUFFIX
from kbcore.summary_need import tags_needing_summary

pytestmark = pytest.mark.usefixtures("kb")
_number = itertools.count(1)


@pytest.fixture(autouse=True)
def _ten(monkeypatch):
    monkeypatch.setattr(settings, "kb_summary_new_notes", 10)


def notes(count: int, tag: str = "hw:pump") -> list[int]:
    return [
        ingest("acme", "note", f"pump {n}", f"Pump {n} stops at {n} volts.", tags=[tag])
        for n in itertools.islice(_number, count)
    ]


def summary(sources: list[int], tag: str = "hw:pump") -> int:
    return consolidation.create_summary("acme", tag, "The pumps stop when it is dry.", sources)


def shown(item_id: int, tool: str) -> None:
    with db.transaction() as conn:
        conn.execute("INSERT INTO access_log (item_id, tool) VALUES (%s, %s)", (item_id, tool))


def older(item_ids: list[int], days: int) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE items SET created_at = created_at - %(age)s, updated_at = updated_at - %(age)s "
            "WHERE id = ANY(%(ids)s)",
            {"age": timedelta(days=days), "ids": item_ids},
        )


def archive() -> int:
    """The step of the nightly pass that takes what nobody used for a long time."""
    unused = timedelta(days=settings.kb_archive_after_days)
    return consolidation.archive_stale(datetime.now(UTC) - unused)


def reject(item_id: int) -> None:
    review.reject(review.queue_review(item_id, "unverified_extraction"))


def test_a_first_summary_waits_for_enough_notes():
    notes(9)
    assert tags_needing_summary(None) == []
    notes(1)
    assert tags_needing_summary(None) == [("acme", "hw:pump", 10)]


def test_a_summary_that_nobody_read_waits_until_half_of_its_notes_are_new():
    summary(notes(30))
    notes(14)
    assert tags_needing_summary(None) == []
    notes(1)
    assert tags_needing_summary(None) == [("acme", "hw:pump", 15)]


@pytest.mark.parametrize("tool", ["mcp.kb_get", "mcp.kb_search", "web.search", "cli.search"])
def test_a_summary_that_somebody_read_is_written_again_after_three_notes_and_first(tool):
    shown(summary(notes(30)), tool)
    notes(2)
    assert tags_needing_summary(None) == []
    notes(1)
    notes(40, "hw:valve")
    assert tags_needing_summary(None) == [("acme", "hw:pump", 3), ("acme", "hw:valve", 40)]


@pytest.mark.parametrize(
    "tool", ["rest.search", "rest.recall", f"mcp.kb_search{COLLAPSE_PARITY_SUFFIX}"]
)
def test_what_a_hook_put_into_a_prompt_or_search_folded_away_was_read_by_nobody(tool):
    shown(summary(notes(30)), tool)
    notes(5)
    assert tags_needing_summary(None) == []


def test_only_the_newest_summary_counts_as_read():
    shown(summary(notes(30)), "mcp.kb_get")
    summary(notes(3))
    notes(3)
    assert tags_needing_summary(None) == []


def test_a_source_that_was_turned_down_is_a_change_and_a_duplicate_is_none():
    """The summary still states what a rejected note said."""
    sources = notes(6)
    shown(summary(sources), "mcp.kb_get")
    for item_id in sources[:3]:
        consolidation.mark_duplicate(item_id, sources[-1])
    assert tags_needing_summary(None) == []
    notes(1)
    for item_id in sources[3:5]:
        items.archive_item(item_id)
    assert tags_needing_summary(None) == [("acme", "hw:pump", 3)]


@pytest.mark.parametrize("read", [True, False])
def test_what_the_archive_takes_for_its_age_is_no_change(monkeypatch, read):
    """The notes of a finished project go one by one, and its summary is what is left of them."""
    sources = notes(30)
    written = summary(sources)
    if read:
        shown(written, "mcp.kb_get")
    older(sources, 180)
    assert archive() == 30
    assert tags_needing_summary(None) == []
    monkeypatch.setattr(settings, "kb_archive_after_days", 3650)  # how to stop the archive
    assert tags_needing_summary(None) == []


def test_an_old_note_that_is_turned_down_is_a_change_beside_those_the_archive_took():
    sources = notes(30)
    shown(summary(sources), "mcp.kb_get")
    older(sources, 200)
    for item_id in sources[:3]:
        reject(item_id)
    assert archive() == 27
    assert tags_needing_summary(None) == [("acme", "hw:pump", 3)]


def test_with_zero_three_new_notes_are_enough_for_every_topic(monkeypatch):
    monkeypatch.setattr(settings, "kb_summary_new_notes", 0)
    summary(notes(30))
    notes(3)
    assert tags_needing_summary(None) == [("acme", "hw:pump", 3)]


def test_a_hook_gets_no_summary_and_everybody_else_does(monkeypatch):
    from kbrest.server import build_app

    token = "kbtest-" + "0" * 32
    monkeypatch.setattr(settings, "kb_token", token)
    client = TestClient(build_app(), headers={"Authorization": f"Bearer {token}"})
    written = summary(notes(3))

    def found(**params) -> bool:
        answer = client.get("/api/search", params={"q": "pumps stop dry", **params})
        return written in [hit["item_id"] for hit in answer.json()]

    assert found()
    assert not found(boost_project="acme"), "as the hooks ask"
    assert found(boost_project="acme", type="summary")
    assert written in [h.item_id for h in search.search("pumps stop dry", boost_project="acme")]
