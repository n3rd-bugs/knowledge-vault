"""A topic summary is written again when somebody read the last one or its notes changed a lot.

On 2026-12-23 the pass wrote 620 in three hours; of 5,457 summaries 66 had ever been opened.
Real DB in kb_test: need is derived from what is stored.
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from kbcore import consolidation, db, items, llm, review, review_auto, search
from kbcore.config import settings
from kbcore.ingest import ingest
from kbcore.search_rank import COLLAPSE_PARITY_SUFFIX
from kbcore.summary_need import tags_needing_summary
from kbcore.supersede import supersede
from kbworker import tail_ops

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


def correct(item_id: int) -> int:
    return supersede(item_id, new_body=f"It has {next(_number)} bar.", reason="wrong")


def nights(count: int) -> list[int]:
    """How many summaries each of these nights writes."""
    return [tail_ops._summaries(None) for _ in range(count)]


def status(item_id: int) -> str:
    return items.get_item(item_id).status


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


def test_a_note_that_was_corrected_after_the_archive_took_it_counts_as_a_replaced_one():
    """It still carries the reason of the archive, but now the summary states something wrong."""
    sources = notes(7)
    shown(summary(sources), "mcp.kb_get")
    older(sources[:1], 180)
    assert archive() == 1
    correct(sources[0])
    assert tags_needing_summary(None) == [("acme", "hw:pump", 2)]


@pytest.mark.parametrize(("read", "due"), [(True, [("acme", "hw:pump", 2)]), (False, [])])
def test_one_note_that_was_corrected_is_enough_for_a_summary_that_was_read(read, due):
    """Search showed the corrected note, and right behind it the summary with the wrong one."""
    sources = notes(7)
    written = summary(sources)
    if read:
        shown(written, "mcp.kb_search")
    correct(sources[0])
    assert tags_needing_summary(None) == due


def test_two_notes_that_were_rejected_are_not_enough():
    sources = notes(7)
    shown(summary(sources), "mcp.kb_get")
    reject(sources[0])
    reject(sources[1])
    assert tags_needing_summary(None) == []


def test_a_summary_that_is_out_of_use_states_nothing_wrong():
    sources = notes(7)
    written = summary(sources)
    shown(written, "mcp.kb_get")
    correct(sources[0])
    items.archive_item(written)
    assert tags_needing_summary(None) == []


def test_one_corrected_note_does_not_cost_a_finished_project_its_summary():
    """A new summary can only tell what the notes say that are still in use."""
    sources = notes(30)
    shown(summary(sources), "mcp.kb_get")
    older(sources[:1], 180)
    assert archive() == 1
    correct(sources[-1])
    assert tags_needing_summary(None) == []
    notes(1)
    assert tags_needing_summary(None) == [("acme", "hw:pump", 3)]


def test_a_corrected_note_leads_to_one_new_summary_without_the_wrong_one(monkeypatch):
    given = []

    def summarize(_tag, sources):
        given.append({source["id"] for source in sources})
        return "The pumps stop."

    monkeypatch.setattr(llm, "summarize_items", summarize)
    sources = notes(7)
    in_use = old = summary(sources)
    new = correct(sources[0])
    written = []
    for _ in range(4):
        shown(in_use, "mcp.kb_search")
        written += nights(1)
        in_use = items.get_item(old).superseded_by or old
    assert written == [1, 0, 0, 0]
    assert given == [{*sources[1:], new}]
    assert status(old) == "superseded"


@pytest.mark.parametrize(
    "how", ["rejected", "archived by the owner", "replaced", "replaced after the archive took it"]
)
def test_a_summary_goes_out_of_use_when_its_notes_were_turned_down(monkeypatch, how):
    """Two are left, too few for a new one, and search went on showing what the others said."""
    monkeypatch.setattr(llm, "summarize_items", lambda *_: "The pumps stop.")
    sources = notes(5)
    old = summary(sources)
    shown(old, "mcp.kb_get")
    for item_id in sources[:3]:
        if how == "rejected":
            reject(item_id)
        elif how == "archived by the owner":
            items.archive_item(item_id, reason="noise")
        else:
            if how != "replaced":
                older([item_id], 180)
                assert archive() == 1
            supersede(item_id, new_item_id=notes(1, "hw:valve")[0], reason="it is the valve")
    assert nights(3) == [0, 0, 0]
    assert status(old) == "archived" and items.get_item(old).meta["archived"]["reason"]
    assert [status(item_id) for item_id in sources[3:]] == ["active", "active"]
    notes(1)
    assert nights(2) == [1, 0], "with a third note the topic has a summary again"


@pytest.mark.parametrize("turned_down", [0, 3, 5])
def test_a_summary_stays_when_the_archive_took_one_of_its_notes(turned_down):
    """It is what is left of that note. The nightly pass closes the review row of an archived
    note as well, so a closed row does not say that somebody rejected it."""
    sources = notes(6)
    old = summary(sources)
    shown(old, "mcp.kb_get")
    older(sources, 200)
    rows = [review.queue_review(item_id, "unverified_extraction") for item_id in sources]
    for row in rows[:turned_down]:
        review.reject(row)
    assert archive() == 6 - turned_down == review_auto.close_moot_rows()
    assert nights(3) == [0, 0, 0]
    assert status(old) == "active"


def test_a_verified_summary_stays_when_its_notes_were_turned_down():
    sources = notes(5)
    old = summary(sources)
    shown(old, "mcp.kb_get")
    review.promote(review.queue_review(old, "unverified_extraction"))
    for item_id in sources[:3]:
        reject(item_id)
    assert nights(2) == [0, 0]
    assert status(old) == "active"


def test_an_old_summary_that_does_not_name_its_notes_stays():
    sources = notes(3)
    old = summary(sources)
    with db.transaction() as conn:
        conn.execute("UPDATE items SET meta = meta - 'source_ids' WHERE id = %s", (old,))
    for item_id in sources:
        reject(item_id)
    assert not consolidation.retire_summary("acme", "hw:pump")
    assert status(old) == "active"


def test_only_the_summary_of_that_topic_in_that_project_goes_out_of_use():
    pumps, valves = notes(3), notes(3, "hw:valve")
    elsewhere = [
        ingest("globex", "note", f"pump {n}", f"Pump {n} is blue.", tags=["hw:pump"])
        for n in range(3)
    ]
    old, valve = summary(pumps), summary(valves, "hw:valve")
    other = consolidation.create_summary("globex", "hw:pump", "The pumps are blue.", elsewhere)
    for item_id in (pumps[0], valves[0], elsewhere[0]):
        reject(item_id)
    assert consolidation.retire_summary("acme", "hw:pump")
    assert [status(i) for i in (old, valve, other)] == ["archived", "active", "active"]
    assert not consolidation.retire_summary("acme", "hw:pump"), "the log names each one once"


def test_a_summary_stays_when_its_notes_were_only_merged():
    """Nobody turned them down: what they said is in the copy."""
    sources = notes(4)
    old = summary(sources)
    for item_id in sources[1:]:
        consolidation.mark_duplicate(item_id, sources[0])
    assert not consolidation.retire_summary("acme", "hw:pump")
    assert status(old) == "active"


def test_a_summary_stays_when_its_notes_are_only_too_long_for_the_model(monkeypatch):
    monkeypatch.setattr(
        tail_ops.summary_budget, "fit_summary_sources", lambda _tag, sources: ([], len(sources))
    )
    sources = notes(6)
    old = summary(sources)
    shown(old, "mcp.kb_get")
    for item_id in sources[:3]:
        reject(item_id)
    assert nights(2) == [0, 0]
    assert status(old) == "active"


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
