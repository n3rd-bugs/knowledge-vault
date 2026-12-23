"""Real-DB tests: idempotent ingest, hybrid search filters, supersede visibility.

Run against the compose Postgres in the isolated kb_test schema; Ollama is
mocked (deterministic embeddings) per CLAUDE.md.
"""

from __future__ import annotations

import pytest

from kbcore import db, graph
from kbcore.errors import InvalidOperation, NotFound
from kbcore.ingest import ingest
from kbcore.items import get_item
from kbcore.search import search
from kbcore.supersede import supersede

pytestmark = pytest.mark.usefixtures("kb")

GOTCHA = dict(
    project="motor-ctl",
    type="gotcha",
    title="BMS3310 ADC channel gotcha",
    body="The BMS3310 needs ADC settling time; the first sample is stale.",
    tags=["protocol:spi", "hw:bms3310"],
)


def _counts() -> tuple[int, int, int]:
    with db.connect() as conn:
        items = conn.execute("SELECT count(*) FROM items").fetchone()[0]
        sources = conn.execute("SELECT count(*) FROM sources").fetchone()[0]
        chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    return items, sources, chunks


def test_ingest_is_idempotent():
    first = ingest(**GOTCHA)
    assert first is not None
    after_first = _counts()
    second = ingest(**GOTCHA)
    assert second is None
    assert _counts() == after_first, "re-ingest must add zero rows"


def test_ingest_scrubs_before_storing():
    fake = "ghp_" + "0" * 36
    item_id = ingest(project="p", type="note", title="leaky note", body=f"token {fake} leaked")
    item = get_item(item_id)
    assert fake not in item.body
    assert item.meta["redactions"] == {"github_token": 1}


def test_a_glued_jwt_scrubs_as_it_always_did_and_reingest_stays_a_noop():
    """The jwt pattern was rewritten (linear) on 2026-10-28; its output must not
    change, or a re-sent transcript stops deduping against its stored copy."""
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlF"
    note = dict(project="p", type="note", title="callback url", body=f"/cb?id_token%3D{jwt}&x=1")
    item = get_item(ingest(**note))
    assert item.body == "/cb?id_token%3D[REDACTED:jwt]&x=1", "the 3D glued prefix stays"
    after_first = _counts()
    assert ingest(**note) is None
    assert _counts() == after_first


def test_a_google_access_token_is_scrubbed_and_reingest_stays_a_noop():
    """The ya29. shape joined SECRET_PATTERNS on 2026-10-28 (kbcore.logsafe) — the
    ingest path must redact it AND stay idempotent (CLAUDE.md hard rule 3)."""
    fake = "ya29." + "a0AfB_" + "z" * 80  # the vendor shape, not a live token
    note = dict(project="p", type="note", title="pasted log", body=f"GET /tokeninfo?x={fake} 200")
    item_id = ingest(**note)
    item = get_item(item_id)
    assert fake not in item.body and "[REDACTED:google_access_token]" in item.body
    assert item.meta["redactions"] == {"google_access_token": 1}
    after_first = _counts()
    assert ingest(**note) is None, "the same paste again is a duplicate, not a second item"
    assert _counts() == after_first


def test_search_finds_by_keyword_and_filters_by_tags():
    ingest(**GOTCHA)
    ingest(
        project="report-tools",
        type="snippet",
        title="chart axis snippet",
        body="Set TickLabel.OUTSIDE on the Axis in the chart package.",
        tags=["lang:js"],
    )
    hits = search("ADC channel", tags=["protocol:spi"])
    assert hits and hits[0].title == GOTCHA["title"]
    assert all("protocol:spi" in h.tags for h in hits)
    assert search("ADC channel", tags=["protocol:i2c"]) == []


def test_search_project_filter_and_boost():
    ingest(**GOTCHA)
    other = dict(
        GOTCHA,
        project="other-proj",
        title="BMS3310 ADC channel gotcha (copy)",
        body=GOTCHA["body"] + " Seen again on the second board.",
    )
    ingest(**other)
    scoped = search("ADC channel", project="other-proj")
    assert {h.project for h in scoped} == {"other-proj"}
    boosted = search("ADC channel", boost_project="other-proj")
    assert boosted[0].project == "other-proj", "the project boost must float the near-tied copy"


def test_supersede_hides_old_from_default_search_and_flag_recovers_it():
    old_id = ingest(**GOTCHA)
    new_id = supersede(
        old_id,
        new_body="Correction: BMS3310 wants ADC settling time of 40 us; verified on scope.",
        reason="scoped the input, original note wording was ambiguous",
    )
    default_ids = {h.item_id for h in search("BMS3310 ADC")}
    assert old_id not in default_ids
    assert new_id in default_ids
    with_old = {h.item_id for h in search("BMS3310 ADC", include_superseded=True)}
    assert old_id in with_old
    old = get_item(old_id)
    assert old.status == "superseded" and old.superseded_by == new_id
    assert any(r.rel == "supersedes" for r in old.relations)
    # raw body untouched (Invariant 1)
    assert old.body == "The BMS3310 needs ADC settling time; the first sample is stale."


def test_supersede_guards():
    item_id = ingest(**GOTCHA)
    with pytest.raises(InvalidOperation):
        supersede(item_id, reason="no replacement given")
    with pytest.raises(NotFound):
        supersede(999999, new_body="x", reason="missing old item")
    supersede(item_id, new_body="replacement text for the gotcha", reason="r")
    with pytest.raises(InvalidOperation):
        supersede(item_id, new_body="again", reason="already superseded")


def test_link_fixes_relation():
    bug = ingest(project="p", type="bug", title="QEI counter jumps", body="256 off on a reversal.")
    fix = ingest(project="p", type="note", title="QEI fix", body="Copy it with interrupts off.")
    graph.link(fix, "fixes", bug)
    assert any(r.rel == "fixes" and r.dst_id == bug for r in get_item(fix).relations)
    with pytest.raises(InvalidOperation):
        graph.link(fix, "not-a-rel", bug)


def test_code_ref_roundtrip():
    item_id = ingest(
        project="motor-ctl",
        type="gotcha",
        title="anchored",
        body="Some knowledge about code.",
        code_ref={"repo": "motor-ctl", "path": "src/drv8706.c", "lines": "88-131"},
    )
    item = get_item(item_id)
    assert item.code_ref is not None
    assert item.code_ref.render() == "↳ motor-ctl:src/drv8706.c:88-131"
    hits = search("knowledge about code")
    assert hits and hits[0].code_ref and hits[0].code_ref.path == "src/drv8706.c"
