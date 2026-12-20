"""One public address for the connector and the web page (docs/PUBLIC_ADDRESS.md)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastmcp import FastMCP
from starlette.routing import Mount
from starlette.testclient import TestClient

from kbcore.config import settings
from kbmcp import server as mcp_server
from kbweb import server as web_server

ROOT = Path(__file__).resolve().parent.parent
MASTER = "kbtest-" + "0" * 32


def _rule() -> re.Pattern[str]:
    """The tunnel's path rule, from the document that the owner copies it from."""
    lines = (ROOT / "docs" / "PUBLIC_ADDRESS.md").read_text().splitlines()
    (rule,) = [line.strip() for line in lines if line.strip().startswith("^/")]
    return re.compile(rule)


@pytest.fixture()
def connector_paths(monkeypatch) -> set[str]:
    monkeypatch.setattr(settings, "kb_token", MASTER)
    monkeypatch.setattr(settings, "kb_oauth_enabled", True)
    monkeypatch.setattr(settings, "google_client_id", "client.apps.example.com")
    monkeypatch.setattr(settings, "google_client_secret", "secret-for-testing")
    monkeypatch.setattr(settings, "kb_public_url", "https://kb.example.com")
    app = FastMCP("paths", auth=mcp_server._build_auth()).http_app(path="/mcp", json_response=True)
    return {route.path for route in app.routes}


def test_the_rule_sends_every_path_of_the_connector_to_the_connector(connector_paths):
    assert {"/mcp", "/authorize", "/token", "/register", "/consent", "/auth/callback"} <= (
        connector_paths
    )
    assert any(path.startswith("/.well-known/") for path in connector_paths)
    missed = {path for path in connector_paths if not _rule().search(path)}
    assert not missed, f"the tunnel would send these to the web page: {missed}"


def test_the_rule_takes_no_path_away_from_the_web_page():
    rule = _rule()
    paths = {r.path + ("/app.js" if isinstance(r, Mount) else "") for r in web_server.ROUTES}
    assert {"/", "/login", "/auth/google/callback", "/mail", "/static/app.js"} <= paths
    taken = {path for path in paths if rule.search(path)}
    assert not taken, f"the tunnel would send these to the connector: {taken}"
    assert not rule.search("/mcpx") and not rule.search("/tags/token")


@pytest.fixture()
def web(kb, monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "kb_token", MASTER)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    monkeypatch.setattr(settings, "kb_public_rest_url", "https://api.example.com/")
    return TestClient(web_server.build_app(), base_url="https://testserver", follow_redirects=False)


def _policy(response) -> dict[str, str]:
    parts = response.headers["content-security-policy"].split("; ")
    return dict(part.split(" ", 1) for part in parts)


def test_every_answer_carries_the_browser_rules(web):
    answers = [web.get("/"), web.get("/login"), web.get("/static/app.js"), web.get("/nothing-here")]
    web.post("/login", data={"token": MASTER})
    answers += [web.get("/"), web.get("/export.csv"), web.get("/nothing-here")]
    assert [a.status_code for a in answers] == [302, 200, 200, 302, 200, 200, 404]
    for answer in answers:
        policy = _policy(answer)
        assert policy["default-src"] == "'none'" and policy["script-src"] == "'self'"
        assert policy["frame-ancestors"] == "'none'" and policy["base-uri"] == "'none'"
        assert policy["connect-src"] == "'self' https://api.example.com"
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert answer.headers["strict-transport-security"] == "max-age=31536000"


def test_without_a_rest_address_the_page_talks_only_to_itself(web, monkeypatch):
    monkeypatch.setattr(settings, "kb_public_rest_url", "")
    assert _policy(web.get("/login"))["connect-src"] == "'self'"


def test_no_template_needs_a_script_that_the_browser_refuses():
    for template in (ROOT / "src" / "kbweb" / "templates").rglob("*.html"):
        text = template.read_text()
        for tag in re.findall(r"<script\b[^>]*>", text, re.I):
            assert 'src="/static/' in tag, f"{template.name}: {tag}"
        assert not re.search(r"<[^>]*\son[a-z]+\s*=", text, re.I), template.name
        assert "javascript:" not in text.lower(), template.name
