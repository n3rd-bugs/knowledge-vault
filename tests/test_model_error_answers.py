"""A model that fails answers a client with one constant sentence (kbcore.errors.client_text).

The text of such an error names the embedding host, with the password if its URL holds one. That
is for the server's log. Real DB in kb_test via the `kb` fixture; only the models are mocked.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable

import pytest
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from kbcore import embed, jobs, llm
from kbcore.config import settings
from kbcore.errors import (
    MODEL_ERROR_TEXT,
    EmbedderUnavailable,
    ExtractionFailed,
    ExtractorUnavailable,
)
from kbcore.ingest import ingest
from kbworker import consolidate, watcher

pytestmark = pytest.mark.usefixtures("kb")

TEST_TOKEN = "kbtest-" + "0" * 32
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}
HOST = "http://acme:letmein@embed.example.com:11434"
DETAIL = f"embedding call to {HOST} failed: HTTPStatusError: 500 for {HOST}/api/embed"
MODEL_ERRORS = [EmbedderUnavailable, ExtractorUnavailable, ExtractionFailed]


@pytest.fixture()
def item() -> int:
    return ingest("acme", "note", "Relay chatter", "The relay chatters when it is cold.")


@pytest.fixture()
def fail(item, monkeypatch) -> Callable[[type[Exception]], None]:
    """``fail(error)``: from now on nothing can be embedded."""

    def arm(error: type[Exception]) -> None:
        def down(texts, **kw):
            raise error(DETAIL)

        monkeypatch.setattr(embed, "embed_texts", down)

    return arm


@pytest.fixture()
def server(monkeypatch) -> None:
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")


def _tool(name: str, args: dict) -> str:
    import asyncio

    from fastmcp import Client

    from kbmcp.server import mcp

    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool(name, args)).content[0].text

    return asyncio.run(run())


@pytest.mark.parametrize("error", MODEL_ERRORS)
def test_every_mcp_tool_that_embeds_gives_the_sentence_and_logs_the_detail(
    item, fail, error, caplog
):
    fail(error)
    calls = {
        "kb_save": {"project": "acme", "type": "note", "title": "t", "body": "b"},
        "kb_supersede": {"old_id": item, "reason": "r", "new_body": "better"},
        "kb_put_doc": {"project": "acme", "name": "log.txt", "content": "a log"},
    }
    if error is ExtractionFailed:  # without the embedder a search answers from its texts
        calls["kb_search"] = {"query": "relay"}
    for name, args in calls.items():
        caplog.clear()
        with pytest.raises(ToolError) as err:
            _tool(name, args)
        assert str(err.value) == MODEL_ERROR_TEXT, name
        assert DETAIL in caplog.text, f"{name}: the detail is for the log"


def test_a_deep_search_gives_the_sentence_when_its_language_model_fails(monkeypatch, caplog):
    """The only tool that waits for the language model: those errors name the server's Ollama."""

    def away(*args, **kw):
        raise ExtractorUnavailable(DETAIL)

    monkeypatch.setattr(llm, "chat", away)
    with pytest.raises(ToolError) as err:
        _tool("kb_deep_search", {"question": "why does the relay chatter?"})
    assert str(err.value) == MODEL_ERROR_TEXT and DETAIL in caplog.text


@pytest.mark.parametrize("error", MODEL_ERRORS)
def test_rest_gives_the_sentence_with_a_503_and_logs_the_detail(item, fail, error, caplog, server):
    from kbrest.server import build_app

    client = TestClient(build_app())
    fail(error)
    note = {"project": "acme", "type": "note", "title": "t", "body": "b"}
    answers = [
        client.post("/api/items", json=note, headers=AUTH),
        client.post(
            f"/api/items/{item}/supersede", json={"reason": "r", "new_body": "x"}, headers=AUTH
        ),
    ]
    if error is ExtractionFailed:
        answers.append(client.get("/api/search", params={"q": "relay"}, headers=AUTH))
    for answer in answers:
        assert (answer.status_code, answer.json()) == (503, {"error": MODEL_ERROR_TEXT})
    logged = [r for r in caplog.records if r.name == "kbrest" and DETAIL in r.getMessage()]
    assert len(logged) == len(answers) and logged[0].levelno == logging.WARNING


def test_the_search_page_gives_the_sentence_too(fail, server, caplog):
    from kbweb.server import build_app

    client = TestClient(build_app(), base_url="https://testserver")
    client.post("/login", data={"token": TEST_TOKEN})
    fail(ExtractionFailed)
    with caplog.at_level(logging.INFO, logger="kbweb"):
        page = client.get("/", params={"q": "relay"})
    assert page.status_code == 400 and MODEL_ERROR_TEXT in html.unescape(page.text)
    assert "embed.example.com" not in page.text and DETAIL in caplog.text


def test_a_job_that_failed_in_the_worker_reports_the_sentence(monkeypatch, caplog, server):
    """The reason is stored, and that is what the MCP tool and REST show."""
    from kbrest.server import build_app

    def no_model(*args, **kw):
        raise ExtractorUnavailable(DETAIL)

    monkeypatch.setattr(watcher, "deep_search", no_model)
    monkeypatch.setattr(consolidate, "main", no_model)
    job = jobs.enqueue_deep_search("why does the relay chatter?")
    jobs.request_consolidation("rest")
    watcher._drain_deep_search_jobs()
    watcher._drain_consolidation_requests()

    reason = f"ExtractorUnavailable: {MODEL_ERROR_TEXT}"
    status = _tool("kb_deep_search_status", {"job_id": job})
    assert status == f"deep-search job {job} failed: {reason}"
    run = TestClient(build_app()).get("/api/consolidate", headers=AUTH).json()["status"]
    assert (run["status"], run["result"]) == ("failed", {"error": reason})
    assert caplog.text.count(DETAIL) >= 2


def test_a_wrong_request_still_says_what_is_wrong_with_it(monkeypatch):
    with pytest.raises(ToolError, match="^item 999 does not exist$"):
        _tool("kb_get", {"id": 999})
    # This one was filed as a model that is away, and would have become the sentence.
    monkeypatch.setattr(llm, "chat", lambda *args, **kw: pytest.fail("it asked a model"))
    with pytest.raises(ToolError, match="^deep search needs a non-empty question$"):
        _tool("kb_deep_search", {"question": "  "})
