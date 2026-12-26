"""The timeline shows the trust of every item and can be narrowed (kbcore.items.timeline).

Most of what arrives is extracted at night and reviewed by nobody. Without a label it read as the
project's settled history, and without a filter it pushed the decisions of the past weeks out of
the list. Real DB in kb_test via the `kb` fixture.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from kbcore import db, graph, items
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest
from kbcore.models import ITEM_TYPES
from kbmcp.server import kb_timeline

pytestmark = pytest.mark.usefixtures("kb")

TEST_TOKEN = "kbtest-" + "0" * 32
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture()
def ids() -> dict[str, int]:
    """One project with something a person decided and what the nights added."""
    return {
        "decision": ingest("acme", "decision", "Use a relay", "It is cheap."),
        "gotcha": ingest("acme", "gotcha", "Relay chatter", "When cold.", trust="unverified"),
        "note": ingest("acme", "note", "Bench is cold", "18 degrees.", trust="unverified"),
        "summary": ingest("acme", "summary", "Summary of relays", "Two.", trust="unverified"),
    }


@pytest.fixture()
def web(monkeypatch) -> TestClient:
    from kbweb.server import build_app

    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    client = TestClient(build_app(), base_url="https://testserver")
    assert client.post("/login", data={"token": TEST_TOKEN}).status_code == 200
    return client


@pytest.fixture()
def rest(monkeypatch) -> TestClient:
    from kbrest.server import build_app

    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    return TestClient(build_app())


def _mcp(use):
    from kbmcp.server import mcp

    async def run():
        async with Client(mcp) as client:
            return await use(client)

    return asyncio.run(run())


def _same_vector() -> None:
    """Every lead chunk the same, so that each item is a neighbour of each other one."""
    vector = "[" + ",".join(["1"] + ["0"] * (settings.kb_embed_dim - 1)) + "]"
    with db.transaction() as conn:
        conn.execute("UPDATE chunks SET embedding = %s::vector", (vector,))


# --- trust in every line --------------------------------------------------------------


def test_the_text_of_a_timeline_shows_the_trust_of_every_item(ids):
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (ids["note"],))
    text = kb_timeline("acme")
    days = [i.created_at.date().isoformat() for i in items.timeline("acme")]
    assert text.splitlines() == [
        f"{days[0]} · id {ids['decision']} · decision · verified · Use a relay",
        f"{days[1]} · id {ids['gotcha']} · gotcha · unverified · Relay chatter",
        f"{days[2]} · id {ids['note']} · note · unverified [archived] · Bench is cold",
        f"{days[3]} · id {ids['summary']} · summary · unverified · Summary of relays",
    ]
    resource = _mcp(lambda c: c.read_resource("kb://timeline/acme"))
    assert resource[0].text == text


@pytest.mark.parametrize("path", ["/timeline?project=acme", "/project/acme"])
def test_the_web_lists_show_the_trust_of_every_item(ids, web, path):
    rows = web.get(path).text.split('<div class="tl">')[1:]
    trusts = {
        name: next(r for r in rows if f'href="/item/{item_id}"' in r)
        for name, item_id in ids.items()
    }
    assert 'class="badge verified"' in trusts["decision"]
    assert all('class="badge unverified"' in trusts[n] for n in ("gotcha", "note", "summary"))


def test_similar_and_trace_show_the_trust_too(ids, web, rest):
    _same_vector()
    decision, gotcha = ids["decision"], ids["gotcha"]
    graph.link(gotcha, "fixes", decision)

    similar = _mcp(lambda c: c.call_tool("kb_similar", {"item_id": decision})).content[0].text
    assert f"[gotcha {gotcha} · unverified · acme] Relay chatter" in similar
    assert f"[decision {decision} · verified · acme] Use a relay" in (
        _mcp(lambda c: c.call_tool("kb_similar", {"item_id": gotcha})).content[0].text
    )
    hits = rest.get(f"/api/similar/{decision}", headers=AUTH).json()
    assert {h["item_id"]: h["trust"] for h in hits}[gotcha] == "unverified"

    def check_badge(page: str, item_id: int, trust: str) -> None:
        assert re.search(
            rf'<a href="/item/{item_id}">[^<]*</a>\s*<span class="badge {trust}">{trust}</span>',
            page,
        )

    for source in (decision, gotcha):
        page = web.get(f"/similar/{source}").text
        for item_id in ids.values():
            if item_id != source:
                check_badge(page, item_id, "verified" if item_id == decision else "unverified")

    trace = _mcp(lambda c: c.call_tool("kb_trace", {"node_id": decision})).content[0].text
    root, neighbour, *_ = trace.splitlines()
    assert root.endswith(" · verified] Use a relay")
    assert neighbour.startswith(f"  <-fixes- [gotcha {gotcha} · ")
    assert neighbour.endswith(" · unverified] Relay chatter")
    page = web.get(f"/trace/{decision}").text
    check_badge(page, decision, "verified")
    check_badge(page, gotcha, "unverified")


# --- the filters --------------------------------------------------------------------------


def test_without_a_filter_the_timeline_holds_everything(ids):
    assert [i.item_id for i in items.timeline("acme")] == list(ids.values())
    assert [i.item_id for i in items.timeline("acme", types=[], trust=None)] == list(ids.values())


def test_types_and_trust_narrow_the_timeline_on_every_surface(ids, rest):
    both = [ids["decision"], ids["gotcha"]]
    assert [i.item_id for i in items.timeline("acme", types=["decision", "gotcha"])] == both
    assert [i.item_id for i in items.timeline("acme", trust="verified")] == [ids["decision"]]
    assert [
        i.item_id for i in items.timeline("acme", types=["decision", "note"], trust="unverified")
    ] == [ids["note"]]

    args = {"project": "acme", "types": ["decision", "gotcha"], "trust": "unverified"}
    text = _mcp(lambda c: c.call_tool("kb_timeline", args)).content[0].text
    assert "Relay chatter" in text and len(text.splitlines()) == 1

    answer = rest.get("/api/timeline", params=args, headers=AUTH).json()
    assert [(i["item_id"], i["trust"]) for i in answer] == [(ids["gotcha"], "unverified")]

    with db.transaction() as conn:  # an item without a source counts as verified, as everywhere
        conn.execute("UPDATE items SET source_id = NULL WHERE id = %s", (ids["decision"],))
    assert [i.item_id for i in items.timeline("acme", trust="verified")] == [ids["decision"]]


def test_the_filter_reaches_past_the_newest_items(ids):
    """The point of it: the newest rows no longer decide what fits into the limit."""
    assert items.timeline("acme", limit=2)[0].item_id == ids["note"]
    assert [i.item_id for i in items.timeline("acme", limit=2, types=["decision"])] == [
        ids["decision"]
    ]


def test_an_unknown_type_or_trust_is_refused_with_the_valid_ones(ids, rest):
    with pytest.raises(InvalidOperation) as err:
        items.timeline("acme", types=["decision", "bugfix"])
    assert str(err.value) == f"unknown type 'bugfix'; one of {', '.join(ITEM_TYPES)}"
    with pytest.raises(ToolError, match="unknown trust 'reviewed'; one of verified, unverified"):
        kb_timeline("acme", trust="reviewed")
    answer = rest.get("/api/timeline", params={"project": "acme", "types": "x"}, headers=AUTH)
    assert answer.status_code == 400 and "unknown type 'x'" in answer.json()["error"]


def test_the_note_about_older_items_counts_what_was_really_returned(ids, monkeypatch):
    """A request above the ceiling was cut to it without a word."""
    monkeypatch.setattr(items, "MAX_TIMELINE_LIMIT", 3)
    assert "showing the most recent 3 " in kb_timeline("acme", limit=1000)
    assert "showing the most recent 1 " in kb_timeline("acme", limit=0)
    assert "showing" not in kb_timeline("acme", types=["decision"])


# --- the prompt that briefs a session ----------------------------------------------------


def test_the_briefing_finds_the_settled_decision_behind_a_night_of_extractions(ids):
    """The two calls that the prompt names, made as it writes them. One without a trust filter
    returned only what the last night had extracted."""
    for n in range(50):
        ingest("acme", "gotcha", f"Relay noise {n}", f"Heard {n} times.", trust="unverified")
    prompt = _mcp(lambda c: c.get_prompt("brief-me", {"project": "acme"}))
    calls = re.findall(r"kb_timeline\((.+?)\)", prompt.messages[0].content.text)
    settled, newest = (kb_timeline(**eval(f"dict({args})")) for args in calls)
    assert "Use a relay" not in newest, "the premise: the newest rows do not reach back to it"
    assert "Relay noise 49" in newest and "Bench is cold" not in newest, "and no plain notes"
    (line,) = settled.splitlines()
    assert line.endswith("· decision · verified · Use a relay")
