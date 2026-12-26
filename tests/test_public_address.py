"""One public address for the connector and the web page (docs/PUBLIC_ADDRESS.md)."""

from __future__ import annotations

import re
from pathlib import Path

import fastmcp
import pytest
from fastmcp import FastMCP
from itsdangerous import URLSafeTimedSerializer
from starlette.routing import Mount
from starlette.testclient import TestClient

from kbcore.config import settings
from kbmcp import server as mcp_server
from kbweb import auth as web_auth
from kbweb import server as web_server

ROOT = Path(__file__).resolve().parent.parent
MASTER = "kbtest-" + "0" * 32
GOOGLE_ID = "client.apps.example.com"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"


def _rule() -> re.Pattern[str]:
    """The tunnel's path rule, from the document that the owner copies it from."""
    lines = (ROOT / "docs" / "PUBLIC_ADDRESS.md").read_text().splitlines()
    (rule,) = [line.strip() for line in lines if line.strip().startswith("^/")]
    return re.compile(rule)


@pytest.fixture()
def connector(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "kb_token", MASTER)
    monkeypatch.setattr(settings, "kb_oauth_enabled", True)
    monkeypatch.setattr(settings, "google_client_id", GOOGLE_ID)
    monkeypatch.setattr(settings, "google_client_secret", "secret-for-testing")
    monkeypatch.setattr(settings, "kb_public_url", "https://kb.example.com")
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path)  # where registered programs are kept
    return FastMCP("paths", auth=mcp_server._build_auth()).http_app(path="/mcp", json_response=True)


@pytest.fixture()
def connector_paths(connector) -> set[str]:
    return {route.path for route in connector.routes}


def _register(client: TestClient, address: str):
    return client.post("/register", json={"redirect_uris": [address], "client_name": "Claude"})


def _start_sign_in(client: TestClient, client_id: str, address: str):
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": address,
        "code_challenge": "c" * 43,
        "code_challenge_method": "S256",
        "state": "st8",
    }
    return client.get("/authorize", params=params)


@pytest.mark.parametrize(
    "address",
    [
        CLAUDE,
        "https://claude.com/api/mcp/auth_callback",
        "http://localhost:41234/callback",
        "http://127.0.0.1:8765/callback",
    ],
)
def test_the_sign_in_works_for_claude_and_for_the_own_computer(connector, address):
    client = TestClient(connector, base_url="https://kb.example.com", follow_redirects=False)
    made = _register(client, address)
    assert made.status_code == 201, made.text
    for client_id in (made.json()["client_id"], GOOGLE_ID):
        answer = _start_sign_in(client, client_id, address)
        assert answer.status_code == 302, answer.text
        assert answer.headers["location"].startswith("https://kb.example.com/consent")


@pytest.mark.parametrize(
    "address",
    [
        "https://evil.example/cb",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://claude.ai@evil.example/api/mcp/auth_callback",
        "https://claude.ai:443@evil.example/api/mcp/auth_callback",
        "https://claude.ai:8443/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/auth_callback/../../../share/x",
        "https://claude.ai/share/x",
        "http://claude.ai/api/mcp/auth_callback",
        "http://localhost.evil.example/callback",
    ],
)
def test_the_sign_in_sends_no_code_to_any_other_address(connector, address):
    """The code opens the whole KB as the owner. Closing /register alone would not do: the
    library also takes the Google app's own id, which the web page shows, with any address."""
    client = TestClient(connector, base_url="https://kb.example.com", follow_redirects=False)
    refused = _register(client, address)
    assert refused.status_code == 400 and "invalid_redirect_uri" in refused.text
    known = _register(client, CLAUDE).json()["client_id"]
    for client_id in (known, GOOGLE_ID):
        answer = _start_sign_in(client, client_id, address)
        assert answer.status_code == 400, (client_id, answer.status_code, answer.headers)
        assert "location" not in answer.headers


def test_another_program_is_let_in_by_its_full_address(monkeypatch, connector):
    monkeypatch.setattr(settings, "kb_oauth_redirects", " https://editor.example.com/cb , ,")
    assert settings.oauth_redirects == ["https://editor.example.com/cb"]
    app = FastMCP("one", auth=mcp_server._build_auth()).http_app(path="/mcp", json_response=True)
    client = TestClient(app, base_url="https://kb.example.com", follow_redirects=False)
    assert _register(client, "https://editor.example.com/cb").status_code == 201
    assert _start_sign_in(client, GOOGLE_ID, "https://editor.example.com/cb").status_code == 302
    # the line replaces the default: whoever forgets claude.ai locks it out
    assert _start_sign_in(client, GOOGLE_ID, CLAUDE).status_code == 400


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


@pytest.mark.parametrize("configured", ["", MASTER])
def test_a_copy_of_the_master_token_cannot_make_a_session_cookie(web, monkeypatch, configured):
    """The tunnel refuses KB_TOKEN; a cookie made with it elsewhere must not open the page."""
    monkeypatch.setattr(settings, "kb_web_signing_secret", configured)
    forged = URLSafeTimedSerializer(MASTER, salt=web_auth._SALT).dumps(web_auth.OWNER_IDENTITY)
    for extra in ({}, {"CF-Connecting-IP": "203.0.113.9"}):
        answer = web.get("/admin", headers={"Cookie": f"{web_auth.COOKIE}={forged}"} | extra)
        assert answer.status_code == 302 and answer.headers["location"] == "/login"
    web.post("/login", data={"token": MASTER})  # on the server itself the token still signs in
    assert web.get("/admin").status_code == 200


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


def test_no_cache_on_the_way_keeps_what_only_a_signed_in_person_may_see(web):
    """Cloudflare goes by the ending of the address: it keeps .csv and .css unless forbidden."""
    paths = ["/export.csv?q=x&zz=1", "/export.json", "/tags/zz.css", "/", "/nothing.js"]
    before = [web.get(path) for path in paths]
    assert {a.status_code for a in before} == {302}
    web.post("/login", data={"token": MASTER})
    for answer in before + [web.get(path) for path in paths]:
        assert answer.headers["cache-control"] == "private, no-store"
    assert "no-store" not in web.get("/static/app.js").headers.get("cache-control", "")
    assert web.get("/static/code.css").headers["cache-control"] == "max-age=86400"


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
