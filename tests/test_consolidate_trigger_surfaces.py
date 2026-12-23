"""REST + MCP + CLI surfaces for the on-demand consolidation trigger."""

from __future__ import annotations

import asyncio

import pytest
from starlette.testclient import TestClient

from kbcore import db, jobs
from kbcore.config import settings

TEST_TOKEN = "kbtest-" + "0" * 32
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture(autouse=True)
def _clean(kb):
    with db.transaction() as conn:
        conn.execute("DELETE FROM consolidation_requests")


@pytest.fixture()
def rest(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    from kbrest.server import build_app

    return TestClient(build_app())


# --- REST ---------------------------------------------------------------------------


def test_rest_consolidate_enqueues_and_dedupes(rest):
    r = rest.post("/api/consolidate", headers=AUTH)
    assert r.status_code == 202
    body = r.json()
    assert body["created"] is True and isinstance(body["request_id"], int)
    # second click while pending → same request, created False
    r2 = rest.post("/api/consolidate", headers=AUTH)
    assert r2.json()["created"] is False and r2.json()["request_id"] == body["request_id"]
    # status endpoint reflects it
    st = rest.get("/api/consolidate", headers=AUTH).json()["status"]
    assert st["status"] == "pending" and st["requested_by"] == "rest"


def test_rest_consolidate_requires_auth(rest):
    assert rest.post("/api/consolidate").status_code == 401
    assert rest.get("/api/consolidate").status_code == 401


def test_rest_consolidate_status_hides_the_result_from_a_grantee(rest):
    """The status row's ``result`` is the run's whole counts dict — per-case eval
    telemetry keyed by golden query text, cross-project item ids, project names.
    A minted ``kbg_`` grantee may poll the run's state, never its result; the
    owner still sees it. (POST stays owner-only: a grantee cannot START a run.)"""
    from kbcore import principals

    req_id, _ = jobs.request_consolidation("rest")
    jobs.finish_consolidation(req_id, {"eval_case_top5": {"a synthetic query": [9001]}})
    _pid, token = principals.create_principal("status-grantee", kind="token", role="reviewer")
    grantee = {"Authorization": f"Bearer {token}"}

    r = rest.get("/api/consolidate", headers=grantee)
    assert r.status_code == 200, r.text
    st = r.json()["status"]
    assert st["id"] == req_id and st["status"] == "done", st
    assert "result" not in st, "a grantee read the run's result payload"
    assert "a synthetic query" not in r.text

    owner = rest.get("/api/consolidate", headers=AUTH).json()["status"]
    assert owner["result"] == {"eval_case_top5": {"a synthetic query": [9001]}}
    denied = rest.post("/api/consolidate", headers=grantee)
    assert denied.status_code == 400, denied.text  # the owner gate, as on /api/review


def test_rest_cors_preflight_allows_web_origin(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    monkeypatch.setattr(settings, "kb_web_public_url", "https://web.demo.test")
    from kbrest.server import build_app

    c = TestClient(build_app())
    # preflight carries no bearer — CORS must answer it before the auth check
    r = c.options(
        "/api/consolidate",
        headers={
            "Origin": "https://web.demo.test",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://web.demo.test"


# --- MCP --------------------------------------------------------------------------


def test_mcp_kb_consolidate(kb):
    from fastmcp import Client, FastMCP

    from kbmcp import tools_setup

    mcp = FastMCP(name="kb-test")
    tools_setup.register(mcp)

    async def run():
        async with Client(mcp) as client:
            (tool,) = [t for t in await client.list_tools() if t.name == "kb_consolidate"]
            res = await client.call_tool("kb_consolidate", {})
            return tool, res.content[0].text

    tool, text = asyncio.run(run())
    assert "queued consolidation request" in text
    assert jobs.latest_consolidation_status()["requested_by"] == "mcp"

    # It used to say "poll kb_consolidate again", and the poll after the end of a pass
    # started the next one, hours of GPU time each.
    assert "Call it ONCE" in tool.description and "kb_stats" in text
    assert "poll" not in (tool.description + text).lower()
    first = jobs.claim_pending_consolidation()
    assert "already in progress" in asyncio.run(run())[1]
    jobs.finish_consolidation(first, {})
    assert "queued consolidation request" in asyncio.run(run())[1]
    assert tool.annotations.idempotentHint is False, "a client may repeat such a call unasked"


# --- CLI --------------------------------------------------------------------------


def test_cli_consolidate_now_and_status(kb):
    from typer.testing import CliRunner

    from kbcli.main import app

    runner = CliRunner()
    r = runner.invoke(app, ["consolidate-now"])
    assert r.exit_code == 0 and "queued consolidation request" in r.output
    r2 = runner.invoke(app, ["consolidate-status"])
    assert r2.exit_code == 0 and "cli" in r2.output and "pending" in r2.output
