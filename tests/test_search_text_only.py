"""A search answers without the embedder, and says so (kbcore.search_text_only).

Real DB in kb_test via the `kb` fixture; only the embedder is mocked, here as one that no
host serves. The save path is not part of this: it fails without the embedder, as before.
"""

from __future__ import annotations

import logging

import pytest

from kbcore import db, embed
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable
from kbcore.ingest import ingest
from kbcore.search import search
from kbcore.search_text_only import NOTE, note

pytestmark = pytest.mark.usefixtures("kb")

TEST_TOKEN = "kbtest-" + "0" * 32
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture()
def item() -> int:
    return ingest("acme", "gotcha", "Gearbox stall", "The gearbox stalls when the relay is cold.")


@pytest.fixture()
def no_embedder(item, monkeypatch) -> int:
    """One stored item, and from now on no host that can embed."""

    def down(texts, **kw):
        raise EmbedderUnavailable("embedding call failed: ConnectTimeout")

    monkeypatch.setattr(embed, "embed_texts", down)
    return item


def _count(table: str) -> int:
    with db.connect() as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_the_text_legs_answer_and_every_hit_says_so(no_embedder, caplog):
    with caplog.at_level(logging.WARNING, logger="kbcore.search"):
        hits = search("gearbox relay", tool="test")
    assert [h.item_id for h in hits] == [no_embedder]
    assert isinstance(hits, list)
    assert note(hits) == NOTE
    assert hits[0].search_note == NOTE
    assert len([r for r in caplog.records if NOTE in r.message]) == 1


def test_the_identifier_leg_and_the_reranker_still_run(monkeypatch, no_embedder):
    from kbcore import rerank

    symbol = "acme_relay_init"
    with db.transaction() as conn:
        # Only in the title, and in no chunk: the identifier leg alone can find it.
        conn.execute("UPDATE items SET title = %s WHERE id = %s", (symbol, no_embedder))
    monkeypatch.setattr(settings, "kb_rerank_url", "http://rerank.invalid")
    seen: list[list[int]] = []

    def fake_rerank(conn, query, fused, top_n, evidence=None, boost_project=None):
        seen.append([f[0] for f in fused])
        return fused

    monkeypatch.setattr(rerank, "rerank_fused", fake_rerank)
    assert [h.item_id for h in search(symbol, tool="test")] == [no_embedder]
    assert seen == [[no_embedder]]


def test_the_search_test_still_fails_without_the_embedder(no_embedder):
    """tool=None is the nightly measurement: a text-only night must not pass for a normal one."""
    with pytest.raises(EmbedderUnavailable):
        search("gearbox relay", tool=None)


def test_only_the_search_test_asks_the_embedder_patiently(item, monkeypatch):
    asked: list[bool] = []
    real = embed.embed_query

    def spy(text, *, patient=False):
        asked.append(patient)
        return real(text, patient=patient)

    monkeypatch.setattr(embed, "embed_query", spy)
    search("gearbox relay", tool=None)
    search("gearbox relay", tool="test")
    assert asked == [True, False]


def test_a_text_only_search_is_no_miss_but_its_reads_are_logged(no_embedder, monkeypatch):
    monkeypatch.setattr(settings, "kb_miss_relevance_floor", 0.5)
    assert search("nothing like this anywhere", tool="test") == []
    assert search("gearbox relay", tool="test")
    assert _count("search_misses") == 0
    assert _count("access_log") == 1


def test_a_normal_search_carries_no_note(item):
    hits = search("gearbox relay", tool="test")
    assert note(hits) is None
    assert [h.search_note for h in hits] == [None]


def test_mcp_says_it_in_the_first_line(no_embedder):
    from kbmcp.server import kb_search

    out = kb_search("gearbox relay")
    assert out.splitlines()[0] == NOTE
    assert "Gearbox stall" in out
    empty = kb_search("nothing like this anywhere")
    assert empty.splitlines()[0] == NOTE and "no results" in empty


def test_mcp_text_of_a_normal_search_is_unchanged(item):
    from kbmcp.server import kb_search

    assert kb_search("gearbox relay").startswith("1. [KB result")


def test_rest_answers_200_with_the_note_in_each_hit(no_embedder, monkeypatch):
    from starlette.testclient import TestClient

    from kbrest.server import build_app

    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    client = TestClient(build_app())
    r = client.get("/api/search", params={"q": "gearbox relay"}, headers=AUTH)
    assert r.status_code == 200
    assert r.headers["X-KB-Search-Note"] == NOTE
    body = r.json()
    assert isinstance(body, list), "the session hooks read a bare array"
    assert [(h["item_id"], h["search_note"]) for h in body] == [(no_embedder, NOTE)]

    empty = client.get("/api/search", params={"q": "nothing like this anywhere"}, headers=AUTH)
    assert (empty.status_code, empty.json()) == (200, [])
    assert empty.headers["X-KB-Search-Note"] == NOTE, "not the same as a KB that knows nothing"


def test_rest_answer_of_a_normal_search_has_no_note_header(item, monkeypatch):
    from starlette.testclient import TestClient

    from kbrest.server import build_app

    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    r = TestClient(build_app()).get("/api/search", params={"q": "gearbox relay"}, headers=AUTH)
    assert r.status_code == 200 and "X-KB-Search-Note" not in r.headers


def test_the_command_line_says_it_first(no_embedder):
    from typer.testing import CliRunner

    from kbcli.main import app

    out = CliRunner().invoke(app, ["search", "gearbox relay"])
    assert out.exit_code == 0
    assert out.stdout.splitlines()[0] == NOTE
    assert "Gearbox stall" in out.stdout


def test_the_web_page_says_it(no_embedder, monkeypatch):
    from starlette.testclient import TestClient

    from kbweb.server import build_app

    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    client = TestClient(build_app(), base_url="https://testserver")
    client.post("/login", data={"token": TEST_TOKEN})
    page = client.get("/", params={"q": "gearbox relay"})
    assert page.status_code == 200
    assert NOTE in page.text and "Gearbox stall" in page.text


def test_deep_search_stops_before_the_slow_part(no_embedder, monkeypatch):
    """Its report is saved, and saving embeds: minutes of synthesis would be thrown away."""
    from kbcore import deepsearch

    monkeypatch.setattr(deepsearch, "plan_queries", lambda q: [q])
    monkeypatch.setattr(
        deepsearch, "synthesize", lambda *a: pytest.fail("synthesized a report it cannot save")
    )
    with pytest.raises(EmbedderUnavailable):
        deepsearch.deep_search("gearbox relay")


def test_saving_still_fails_without_the_embedder(no_embedder):
    with pytest.raises(EmbedderUnavailable):
        ingest("acme", "note", "Another", "A body that has to be embedded.")
