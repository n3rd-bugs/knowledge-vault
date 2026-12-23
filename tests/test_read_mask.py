"""kbcore.read_mask — text stored before a scrub rule existed is shown without its secrets.

The rows are stored with the scrubber switched off, which is what a rule that comes later looks
like from their side. The stored text stays as it is: this is a mask, not a removal.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient
from typer.testing import CliRunner

from kbcore import (
    browse,
    db,
    deepsearch,
    documents,
    graph,
    items,
    jobs,
    read_mask,
    review,
    save_nudge,
    stats,
)
from kbcore import ingest as ingest_mod
from kbcore.config import settings
from kbcore.models import CodeRef, SearchHit
from kbcore.search import SNIPPET_CHARS, _to_hits, search

SECRET = "hunter42secret"
LOGIN = f'the login is {{"password": "{SECRET}"}} on the test box'
SHOWN = 'the login is {"password": "[HIDDEN:credential]"} on the test box'
TOKEN = "kbtest-" + "0" * 32


@pytest.fixture()
def store(kb, monkeypatch):
    """Ingest as it was before the rules knew the secret."""

    def _store(title: str, body: str, **kw) -> int:
        with monkeypatch.context() as m:
            m.setattr(ingest_mod, "scrub", lambda text: (text, {}))
            m.setattr(ingest_mod, "scrub_tree", lambda value, _red: value)
            iid = ingest_mod.ingest("acme", kw.pop("type", "bug"), title, body, **kw)
        assert iid is not None
        return iid

    return _store


def _sql(query: str, *params: object) -> tuple:
    with db.connect() as conn:
        return conn.execute(query, params).fetchone()


def _write(query: str, *params: object) -> None:
    with db.transaction() as conn:
        conn.execute(query, params)


def test_an_item_is_shown_without_the_secret_and_stored_as_it_was(store):
    iid = store(
        f"token={SECRET} for zorblt",
        LOGIN,
        tags=[f"token:{SECRET}", "lang:python"],
        meta={"quote": LOGIN, "env": {"api_key": f"{SECRET}7"}, "n": 3},
        code_ref=CodeRef(repo="acme", path="a.py", symbol=f"password={SECRET}"),
        uri=f"https://me:{SECRET}@acme.example.com/x",
    )
    _write("UPDATE items SET supersede_reason = %s, superseded_by = id WHERE id = %s", LOGIN, iid)
    [listed] = items.timeline("acme")
    for item in (items.get_item(iid), listed):
        assert SECRET not in item.model_dump_json()
        assert item.title == "token=[HIDDEN:credential] for zorblt"
        assert item.body == item.supersede_reason == item.meta["quote"] == SHOWN
        assert item.tags == ["token:[HIDDEN:credential]", "lang:python"]
        assert item.meta["env"] == {"api_key": "[HIDDEN:credential]"} and item.meta["n"] == 3
        assert item.code_ref.symbol == "password=[HIDDEN:credential]"
        assert item.source_uri == "https://[HIDDEN:url_credentials]@acme.example.com/x"
        assert (item.item_id, item.project, item.status) == (iid, "acme", "active")
    assert _sql("SELECT body FROM items WHERE id = %s", iid) == (LOGIN,)


@pytest.mark.parametrize("before", range(SNIPPET_CHARS - 16, SNIPPET_CHARS + 2, 3))
def test_a_secret_that_the_excerpt_would_cut_in_half_is_hidden_first(store, before):
    """Half a password is in no shape that a rule knows, and it is half a password."""
    head = "zorblt "
    body = head + "x" * (before - len(head) - 10) + " password=" + SECRET + " and so on"
    iid = store("t", body)
    [chunk] = _sql("SELECT text FROM chunks WHERE item_id = %s", iid)
    start = chunk.index(SECRET)
    assert start < SNIPPET_CHARS + 5 and len(chunk) > SNIPPET_CHARS, "the premise: at the cut"
    [hit] = search("zorblt", tool=None)
    without_chunk = _to_hits([(iid, 1.0, "")])[0]  # its excerpt comes from the body
    for text in (hit.snippet, without_chunk.snippet):
        assert SECRET[:3] not in text and len(text) == SNIPPET_CHARS


def test_an_excerpt_never_shows_the_inside_of_a_long_private_key(store):
    lines = "\n".join("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7" for _ in range(160))
    key = f"-----BEGIN PRIVATE KEY-----\n{lines}\n-----END PRIVATE KEY-----\nzorblt"
    iid = store("t", key)
    [hit] = _to_hits([(iid, 1.0, "")])
    assert "MIIEvQ" not in hit.snippet and hit.snippet.startswith("[HIDDEN:private_key]")


def test_only_the_hits_that_are_returned_are_scanned(store, monkeypatch):
    """The mask costs a scan of every excerpt's whole chunk; a search has far more candidates
    than answers."""
    for i in range(4):
        store(f"zorblt {i}", f"zorblt number {i}")
    seen: list[int] = []
    real = read_mask.hidden
    monkeypatch.setattr(read_mask, "hidden", lambda v, *a: (seen.append(len(v)), real(v, *a))[1])
    assert len(search("zorblt", k=2, tool=None)) == 2 and seen == [2]


def test_titles_are_masked_wherever_an_item_is_only_named(store):
    title = f"token={SECRET} zorblt"
    a = store(title, "first body", tags=["tool:x"])
    b = store(title + " again", "second body", tags=["tool:x"])
    graph.link(a, "fixes", b)
    named = [
        [h.title for h in graph.similar(a)],
        [r.title for r in browse.item_refs([a, b]).values()],
        [r.title for r in browse.items_with_tag("tool:x")],
        [n["title"] for n in _items_in(graph.trace("item", a))],
        [t for _id, t in save_nudge._similar_active_bugs("acme", a)],
    ]
    for titles in named:
        assert titles and all(t.startswith("token=[HIDDEN:credential] zorblt") for t in titles)


def _items_in(tree: dict) -> list[dict]:
    below = [node for edge in tree["edges"] for node in _items_in(edge["node"])]
    return [tree, *below] if tree["kind"] == "item" else below


def test_names_that_stand_beside_a_number_are_masked_too(store):
    """The statistics page names the most read items, every start page the most used tags, and
    kb_describe_raw the address of a file."""
    iid = store(
        f"token={SECRET} zorblt",
        "body",
        tags=[f"token:{SECRET}"],
        kind="file",
        uri=f"https://me:{SECRET}@acme.example.com/x",
        raw_content=b"abc",
    )
    items.log_access(iid, "mcp.kb_get")
    [read] = stats.usage_stats()["top_items"]
    assert read == {"item_id": iid, "title": "token=[HIDDEN:credential] zorblt", "count": 1}
    assert stats.stats()["top_tags"] == {"token:[HIDDEN:credential]": 1}
    assert browse.list_tags() == [("token:[HIDDEN:credential]", 1)]
    [source] = _sql("SELECT source_id FROM items WHERE id = %s", iid)
    described = documents.describe_raw(source)
    assert described["uri"] == "https://[HIDDEN:url_credentials]@acme.example.com/x"
    assert described["bytes"] == 3 and len(described["sha256"]) == 64


def test_the_review_queue_is_masked_title_and_detail(store):
    iid = store(f"token={SECRET}", "body")
    detail = {"triage": {"action": "keep", "rationale": LOGIN}, "in_favor_a": 2}
    review.queue_review(iid, "contradiction", detail)
    [entry] = review.list_open_review()
    assert entry.title == "token=[HIDDEN:credential]"
    assert entry.detail["triage"] == {"action": "keep", "rationale": SHOWN}
    assert entry.detail["in_favor_a"] == 2


def test_deep_search_neither_reads_nor_shows_a_stored_secret(store):
    iid = store("t", LOGIN)
    assert deepsearch._fetch_docs([iid])[0]["body"] == SHOWN, "what the model gets to read"
    job = jobs.enqueue_deep_search(f"why does password={SECRET} fail?")
    result = Jsonb({"report": LOGIN, "item_id": iid, "queries": [LOGIN]})
    _write("UPDATE deep_search_jobs SET status = 'done', result = %s WHERE id = %s", result, job)
    status = jobs.deep_search_status(job)
    assert status["question"] == "why does password=[HIDDEN:credential] fail?"
    assert status["result"] == {"report": SHOWN, "item_id": iid, "queries": [SHOWN]}
    assert SECRET not in str(jobs.list_deep_search_jobs())
    assert jobs.deep_search_status(job + 1) is None


def test_every_surface_gets_the_masked_text(store, monkeypatch):
    from kbcli.main import app
    from kbmcp import tools_core, tools_items
    from kbrest.server import build_app

    iid = store("zorblt login", LOGIN)
    monkeypatch.setattr(settings, "kb_token", TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    rest = TestClient(build_app(), headers={"Authorization": f"Bearer {TOKEN}"})
    runner = CliRunner()
    answers = [
        rest.get(f"/api/items/{iid}").text,
        rest.get("/api/search", params={"q": "zorblt"}).text,
        rest.get("/api/timeline", params={"project": "acme"}).text,
        tools_items.kb_get(iid),
        tools_core.kb_search("zorblt"),
        runner.invoke(app, ["get", str(iid)]).output,
        runner.invoke(app, ["search", "zorblt"]).output,
    ]
    for text in answers:
        assert "[HIDDEN:credential]" in text and SECRET not in text


def test_no_page_of_the_web_ui_shows_a_stored_secret(store, monkeypatch):
    """Every page that shows items, by its route: a new page has to pass here too."""
    from kbweb import server, views_export, views_items, views_jobs, views_meta, views_search

    title, more = f"zorblt token={SECRET}", {"tags": [f"token:{SECRET}", "tool:x"]}
    iid = store(title, LOGIN, uri=f"https://me:{SECRET}@acme.example.com/x", **more)
    graph.link(iid, "fixes", store(title + " again", LOGIN + "!", **more))
    review.queue_review(iid, "contradiction", {"triage": {"action": "keep", "rationale": LOGIN}})
    items.log_access(iid, "mcp.kb_get")
    jobs.enqueue_deep_search(f"why does password={SECRET} fail?")
    monkeypatch.setattr(settings, "kb_token", TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    web = TestClient(server.build_app(), base_url="https://testserver")
    assert web.post("/login", data={"token": TOKEN}).status_code == 200
    seen = {"item_id:int": iid, "node_id:int": iid, "tag": "tool:x", "name": "acme"}
    hidden = 0
    for views in (views_search, views_items, views_meta, views_jobs, views_export):
        for route in views.ROUTES:
            path = route.path.replace("{", "%(").replace("}", ")s") % seen
            for query in ({}, {"q": "zorblt", "project": "acme"}):
                page = web.get(path, params=query)
                if page.status_code == 400 and not query:
                    continue  # the export wants a question
                assert page.status_code == 200, (path, page.text[:300])
                assert SECRET not in page.text, path
                hidden += "[HIDDEN:" in page.text
    assert hidden > 10, "the premise: the pages do show these items"


def test_a_corrected_item_does_not_keep_the_mark_of_the_mask(store):
    """Whoever corrects an item sends back what was shown. The new item holds no secret, so its
    text must not claim that the database still does."""
    from kbcore.supersede import supersede

    old = store("t", LOGIN)
    new = supersede(old, new_body=items.get_item(old).body + ", since May", reason="r")
    assert items.get_item(new).body == SHOWN.replace("HIDDEN", "REDACTED") + ", since May"


def test_a_clean_result_comes_back_as_it_is_and_quickly():
    chunk = "The nightly pass asks the stop guard before each project. " * 34
    hits = [
        SearchHit(
            item_id=i, title="Deploy refuses while the pass runs", type="gotcha", project="acme",
            status="active", trust="verified", tags=["tool:docker"], snippet=chunk, score=0.1,
            created_at=datetime.now(UTC),
        )
        for i in range(8)
    ]  # fmt: skip
    assert read_mask.hidden(hits) is hits
    # Two texts that mention the ends of a private key are not one key.
    names = {"a": "-----BEGIN PRIVATE KEY-----", "b": ["-----END PRIVATE KEY-----"]}
    assert read_mask.hidden(names) is names
    assert read_mask.hidden({"n": 1, "none": None}) == {"n": 1, "none": None}
    best = min(_timed(lambda: read_mask.hidden(hits)) for _ in range(20))
    assert best < 0.01, "measured 0.5 ms for 16 KB; the bound leaves room for a busy machine"


def test_one_hit_in_a_long_list_does_not_cost_a_scan_of_every_entry(monkeypatch):
    """The review queue can hold tens of thousands of rows, and the page lists them all."""
    rows = [{"id": i, "title": f"entry {i}", "why": ["seen before"]} for i in range(5000)]
    rows[4321]["why"] = [LOGIN]
    scans: list[int] = []
    real = read_mask.scrub
    monkeypatch.setattr(read_mask, "scrub", lambda t, *a: (scans.append(len(t)), real(t, *a))[1])
    out = read_mask.hidden(rows)
    assert out[4321]["why"] == [SHOWN] and out[4321]["id"] == 4321
    assert out[:4321] == rows[:4321] and out[4322:] == rows[4322:]
    assert len(scans) < 250, "one for each block, and one for each row of the block with the hit"
    assert read_mask.hidden(tuple(rows))[4321]["why"] == [SHOWN]
    del rows[4321]
    assert read_mask.hidden(rows) is rows, "nothing is built anew when there is nothing to hide"


def _timed(fn) -> float:
    started = time.perf_counter()
    fn()
    return time.perf_counter() - started
