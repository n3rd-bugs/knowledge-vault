"""What a correction keeps of the item it corrects, and what it leaves behind.

A correction used to keep the old title, so the live item went on stating the claim it had just
corrected, together with the old quote and the machine's flags. A corrected topic summary was
replaced by machine text at the next refresh, and correcting a duplicate changed nothing that
search serves. Real DB (kb_test), Ollama mocked.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from fastmcp import Client
from starlette.testclient import TestClient
from typer.testing import CliRunner

from kbcore import consolidation, db, graph, items, principals, retired, scope, web_write
from kbcore.config import settings
from kbcore.errors import AlreadySuperseded, InvalidOperation
from kbcore.ingest import ingest
from kbcore.items import get_item
from kbcore.supersede import supersede

pytestmark = pytest.mark.usefixtures("kb")

TOKEN = "kbtest-" + "0" * 32
MACHINE_FLAGS = {
    "quote": "listens on 8080",
    "said_at": "2026-12-01T12:00:00+00:00",
    "quote_repair": {"ratio": 0.97, "model_quote": "listen on 8080"},
    "unresolved_refs": ["OAUTH_TOKEN"],
}


def _api(**extra) -> int:
    return ingest(
        "acme",
        "gotcha",
        "The API listens on 8080",
        "The API listens on port 8080.",
        tags=["protocol:http"],
        **extra,
    )


def _propose(old: int, **kw) -> int:
    return web_write.supersede_for_review(old, reason="wrong port", **kw)[0]


def _correct(old: int, **kw) -> int:
    return supersede(old, reason="wrong port", **kw)


# --- the title --------------------------------------------------------------------


@pytest.mark.parametrize("correct", [_correct, _propose])
def test_a_correction_takes_a_new_title_or_keeps_the_old_one(correct):
    new = correct(
        _api(), new_body="The API listens on port 9090.", title=" The API listens on 9090 "
    )
    assert get_item(new).title == "The API listens on 9090"
    with db.connect() as conn:  # the title leads every chunk, so search sees the new one too
        chunk = conn.execute("SELECT text FROM chunks WHERE item_id = %s", (new,)).fetchone()[0]
    assert "The API listens on 9090" in chunk and "8080" not in chunk

    kept = ingest("acme", "note", "a title that stays right", "a body with a typo")
    for title in (None, "", "  "):
        kept = supersede(kept, new_body=f"a body without {title!r}", title=title, reason="typo")
        assert get_item(kept).title == "a title that stays right"


def test_a_title_belongs_to_a_new_body():
    old, other = _api(), ingest("acme", "note", "another item", "another body")
    with pytest.raises(InvalidOperation, match="title applies only to the new_body path"):
        supersede(old, new_item_id=other, title="renamed", reason="r")
    assert supersede(old, new_item_id=other, title="", reason="r") == other


# --- what goes along ---------------------------------------------------------------


@pytest.mark.parametrize("correct", [_correct, _propose])
def test_a_correction_leaves_the_flags_of_the_old_text_behind(correct):
    old = _api(
        trust="unverified",
        meta={**MACHINE_FLAGS, "branch": "main", "submitted_by": "acme@laptop"},
        code_ref={"repo": "acme-api", "path": "src/serve.py"},
    )
    new = get_item(correct(old, new_body="The API listens on port 9090."))
    assert not set(MACHINE_FLAGS) & set(new.meta)
    assert (new.meta["branch"], new.meta["submitted_by"]) == ("main", "acme@laptop")
    assert new.code_ref.path == "src/serve.py" and new.tags == ["protocol:http"]
    assert set(MACHINE_FLAGS) <= set(get_item(old).meta), "the old item keeps its record"


def test_a_correction_does_not_inherit_why_the_old_item_was_archived():
    old = _api()
    items.archive_item(old, reason="noise")
    new = get_item(supersede(old, new_body="The API listens on port 9090.", reason="wrong port"))
    assert new.status == "active" and "archived" not in new.meta
    assert get_item(old).meta["archived"]["reason"] == "noise"


def test_a_corrected_extraction_feeds_the_topic_summary_again():
    """``unresolved_refs`` keeps an item out of summaries, the correction as well."""
    old = _api(trust="unverified", meta=MACHINE_FLAGS)
    assert consolidation.active_items_with_tag("acme", "protocol:http") == []
    new = supersede(old, new_body="The API listens on port 9090.", reason="wrong port")
    (source,) = consolidation.active_items_with_tag("acme", "protocol:http")
    assert (source["id"], source["trust"]) == (new, "verified")


# --- topic summaries ----------------------------------------------------------------


def test_a_corrected_topic_summary_survives_the_next_refresh_and_feeds_it():
    first = consolidation.create_summary("acme", "tool:docker", "The daemon listens on 1.", [])
    fixed = supersede(first, new_body="The daemon listens on 2.", reason="wrong value")
    note = get_item(fixed)
    assert (note.type, note.trust, note.tags) == ("note", "verified", ["tool:docker"])
    assert not {"topic", "consolidation", "extractor", "source_ids", "source_trust"} & set(
        note.meta
    ), "it is no machine summary any more"

    sources = consolidation.active_items_with_tag("acme", "tool:docker")
    assert [s["id"] for s in sources] == [fixed], "the next summary reads the correction"
    second = consolidation.create_summary("acme", "tool:docker", "a new text", [fixed])
    assert get_item(fixed).status == "active" and get_item(second).status == "active"


def test_the_refresh_leaves_a_verified_summary_alone():
    """Three summaries that people corrected before are still of type summary."""
    meta = {"topic": "tool:docker"}
    checked = ingest("acme", "summary", "Summary", "checked text", tags=["tool:docker"], meta=meta)
    machine = consolidation.create_summary("acme", "tool:docker", "machine text", [])
    assert get_item(checked).status == "active"
    newer = consolidation.create_summary("acme", "tool:docker", "newer machine text", [])
    assert get_item(checked).status == "active"
    assert get_item(machine).superseded_by == newer, "machine text is still replaced"


# --- duplicates ---------------------------------------------------------------------


@pytest.mark.parametrize("how", ["body", "item"])
def test_a_duplicate_is_not_corrected_and_the_active_copy_is_named(how):
    original = ingest("acme", "note", "port note", "The API listens on 8080, says the doc.")
    copy = _api()
    assert consolidation.mark_duplicate(copy, original)
    other = ingest("acme", "note", "the right port", "It is 9090.")
    kw = {"new_body": "It is 9090 now."} if how == "body" else {"new_item_id": other}
    with pytest.raises(InvalidOperation, match=f"is a duplicate of item {original}: correct that"):
        supersede(copy, reason="wrong port", **kw)
    assert get_item(copy).status == "duplicate" and get_item(original).status == "active"

    # the original was replaced meanwhile: its successor is the one to correct
    newer = supersede(original, new_body="The API listens on 8081.", reason="moved")
    with pytest.raises(InvalidOperation, match=f"duplicate of item {newer}: correct that one"):
        supersede(copy, reason="wrong port", **kw)


@pytest.mark.parametrize("how", ["body", "item"])
def test_a_duplicate_without_a_living_copy_is_corrected(how):
    """Both copies left search, so there is no other item to correct: refusing would name
    nothing to do, and the correction is what brings the fact back."""
    original = ingest("acme", "note", "port note", "The API listens on 8080, says the doc.")
    copy = _api()
    assert consolidation.mark_duplicate(copy, original)
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (original,))
    other = ingest("acme", "note", "the right port", "It is 9090.")
    kw = {"new_body": "It is 9090 now."} if how == "body" else {"new_item_id": other}
    new = supersede(copy, reason="wrong port", **kw)
    assert (get_item(copy).status, get_item(copy).superseded_by) == ("superseded", new)
    assert get_item(new).status == "active"


def test_the_fold_is_the_newest_edge_of_a_duplicate():
    """An item may have been derived from another one long before the dedupe folded it."""
    source, original = (ingest("acme", "note", t, f"the text of {t}") for t in ("spec", "port"))
    copy = _api()
    graph.link(copy, "derived_from", source)
    assert consolidation.mark_duplicate(copy, original)
    with db.connect() as conn:
        assert retired.successor(conn, copy) == original


def test_a_replaced_item_names_what_took_over():
    old = _api()
    new = supersede(old, new_body="The API listens on port 9090.", reason="wrong port")
    with pytest.raises(AlreadySuperseded, match=f"already superseded; item {new} took over"):
        supersede(old, new_body="again", reason="again")


def test_a_successor_is_only_named_to_somebody_who_may_read_it():
    old = _api()
    hidden = ingest("globex", "note", "elsewhere", "The API of globex.")
    supersede(old, new_item_id=hidden, reason="moved")
    principals.create_principal("reader", kind="token", role="contributor")
    principals.grant("reader", "acme", rw=True)
    with db.connect() as conn:
        assert retired.successor(conn, old) == hidden
        with scope.use_principal(principals.resolve_name("reader")):
            assert retired.successor(conn, old) is None
            assert retired.describe(conn, old, "superseded") == f"item {old} is superseded"


def test_a_ring_of_retired_items_has_no_successor():
    a, b = _api(), ingest("acme", "note", "b", "body b")
    with db.transaction() as conn:
        for one, other in ((a, b), (b, a)):
            conn.execute(
                "UPDATE items SET status = 'superseded', superseded_by = %s WHERE id = %s",
                (other, one),
            )
        assert retired.successor(conn, a) is None


# --- every surface takes the title and names what it touched --------------------------


def _mcp(tool: str, args: dict) -> str:
    from kbmcp.server import mcp

    async def run() -> str:
        async with Client(mcp) as client:
            return (await client.call_tool(tool, args)).content[0].text

    return asyncio.run(run())


def test_mcp_supersede_and_link_name_the_items():
    old, bug = (
        _api(),
        ingest("globex", "bug", "the client times out", "wrong port", trust="unverified"),
    )
    out = _mcp(
        "kb_supersede",
        {
            "old_id": old,
            "reason": "wrong port",
            "new_body": "The API listens on port 9090.",
            "title": "The API listens on 9090",
        },
    )
    new = get_item(old).superseded_by
    assert out.splitlines() == [
        f"item {old} superseded by {new}",
        f"  {old}: The API listens on 8080 (gotcha, acme, verified)",
        f"  {new}: The API listens on 9090 (gotcha, acme, verified)",
    ]
    out = _mcp("kb_link", {"src_item_id": new, "rel": "fixes", "dst_item_id": bug})
    assert out.splitlines() == [
        f"linked {new} -fixes-> {bug}",
        f"  {bug}: the client times out (bug, globex, unverified)",
        f"  {new}: The API listens on 9090 (gotcha, acme, verified)",
    ]
    out = _mcp("kb_supersede", {"old_id": new, "new_item_id": bug, "reason": "see bug"})
    assert out.splitlines()[1:] == [
        f"  {bug}: the client times out (bug, globex, unverified)",
        f"  {new}: The API listens on 9090 (gotcha, acme, verified)",
    ]


def test_rest_supersede_takes_a_title_and_names_it(monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    from kbrest.server import build_app

    old = _api()
    r = TestClient(build_app()).post(
        f"/api/items/{old}/supersede",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={"reason": "r", "new_body": "Port 9090.", "title": "The API listens on 9090"},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {
        "old_item_id": old,
        "new_item_id": get_item(old).superseded_by,
        "title": "The API listens on 9090",
        "project": "acme",
        "trust": "verified",
    }
    replacement = ingest("acme", "note", "Check the port", "Try 8081", trust="unverified")
    reply = TestClient(build_app()).post(
        f"/api/items/{r.json()['new_item_id']}/supersede",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={"reason": "new port", "new_item_id": replacement},
    )
    assert reply.json()["trust"] == "unverified"


def test_cli_supersede_and_link_name_the_items():
    from kbcli.main import app

    old = _api()
    argv = ["supersede", str(old), "--reason", "r", "--body", "Port 9090.", "--title", "Port 9090"]
    out = CliRunner().invoke(app, argv)
    new = get_item(old).superseded_by
    assert out.exit_code == 0 and get_item(new).title == "Port 9090"
    assert f"  {new}: Port 9090 (gotcha, acme, verified)" in out.output.splitlines()
    out = CliRunner().invoke(app, ["link", str(new), "derived_from", str(old)])
    assert f"  {old}: The API listens on 8080 (gotcha, acme, verified)" in out.output.splitlines()


def test_the_web_form_proposes_a_title(monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    from kbweb.server import build_app

    client = TestClient(build_app(), base_url="https://testserver")
    client.post("/login", data={"token": TOKEN})
    old = _api()
    page = client.get(f"/item/{old}").text
    assert 'name="title"' in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    data = {"csrf": csrf, "new_body": "Port 9090.", "title": "Port 9090", "reason": "r"}
    assert client.post(f"/supersede/{old}", data=data).status_code == 200
    with db.connect() as conn:
        title, status = conn.execute(
            "SELECT title, status FROM items WHERE project = 'acme' AND id > %s", (old,)
        ).fetchone()
    assert (title, status) == ("Port 9090", "pending") and get_item(old).status == "active"
