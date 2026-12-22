"""Mail authorization through the MCP HTTP server and its request middleware."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.providers.google import GoogleProvider

from kbcore import mail_channels, principals, scope
from kbcore.config import settings
from kbcore.db import connect
from kbcore.ingest import ingest
from kbmcp import principal_ctx, server, tools_mail

MASTER = "kbtest-" + "0" * 32
OWNER = "google-owner"
GUEST = "google-guest"
UNKNOWN = "google-unknown"
PC = "trader/pc"
SERVER = "trader/server"
MAIL_TOOLS = {"kb_mail_ids", "kb_mail_read", "kb_mail_send", "kb_mail_done"}


@pytest.fixture()
def world(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", MASTER)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    monkeypatch.setattr(settings, "kb_oauth_enabled", True)
    monkeypatch.setattr(settings, "kb_mail_over_mcp", True)
    monkeypatch.setattr(settings, "kb_public_only", False)
    monkeypatch.setattr(settings, "kb_web_allowed_emails", "boss@example.com")
    monkeypatch.setattr(settings, "google_client_id", "client.apps.example.com")
    monkeypatch.setattr(settings, "google_client_secret", "secret-for-testing")
    monkeypatch.setattr(settings, "kb_public_url", "https://kb.example.com")
    ingest("trader", "note", "seed", "seed body")
    tokens = {}
    for name in ("trader@pc", "trader@server"):
        _, tokens[name] = principals.create_principal(name, kind="token", role="contributor")
        principals.grant(name, "trader", rw=True)
        with scope.use_principal(principals.resolve_name(name)):
            mail_channels.register("Session mailbox")
    principals.create_principal("guest", kind="google", email="guest@example.com")
    principals.grant("guest", "trader", rw=True)
    return tokens


@pytest.fixture()
def app(world, monkeypatch):
    emails = {OWNER: "boss@example.com", GUEST: "guest@example.com", UNKNOWN: "other@example.com"}

    async def verify_google(self, token):
        email = emails.get(token)
        if email is None:
            return None
        return AccessToken(
            token=token, client_id="google", scopes=self.required_scopes, claims={"email": email}
        )

    # Replace the Google token check; leave MultiAuth and request resolution in place.
    monkeypatch.setattr(GoogleProvider, "verify_token", verify_google)
    mcp = FastMCP("mail test", auth=server._build_auth())
    tools_mail.register(mcp)
    mcp.add_middleware(principal_ctx.PrincipalMiddleware())
    monkeypatch.setattr(server, "mcp", mcp)
    return server.build_app()


class HttpMcp:
    """A bare MCP client. The library ties an MCP session to the kind of credential that opened
    it, so every bearer token gets one of its own. The Google accounts share one session on
    purpose: there, only the request itself says who is calling."""

    def __init__(self, client):
        self.client = client
        self.sessions = {}
        self.number = 0

    async def request(self, token, method, params):
        self.number += 1
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        }
        kind = "google" if token in (OWNER, GUEST, UNKNOWN) else token
        if kind in self.sessions:
            headers["Mcp-Session-Id"] = self.sessions[kind]
        elif method != "initialize":
            await self.start(token)
            headers["Mcp-Session-Id"] = self.sessions[kind]
        response = await self.client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": self.number, "method": method, "params": params},
        )
        if method == "initialize" and response.status_code == 200:
            self.sessions[kind] = response.headers["mcp-session-id"]
        if response.status_code != 200:
            return response.status_code, None
        return response.status_code, response.json()

    async def start(self, token=OWNER):
        status, data = await self.request(
            token,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        assert status == 200 and "result" in data

    async def call(self, token, name, arguments=None):
        return await self.request(
            token,
            "tools/call",
            {
                "name": name,
                "arguments": arguments or {},
            },
        )


def send_args(text):
    return {"id": PC, "to": SERVER, "subject": "Hello", "text": text}


def assert_ok(reply, text):
    status, data = reply
    assert status == 200 and not data["result"].get("isError", False)
    assert text in data["result"]["content"][0]["text"]


def assert_refused(reply):
    status, data = reply
    assert status == 200 and data["result"]["isError"]  # signed in, and still not allowed
    assert "Google sign-in" in data["result"]["content"][0]["text"]


def state():
    with connect() as conn:
        messages = conn.execute(
            "SELECT from_address, to_address, sent_by, body FROM mail_messages ORDER BY id"
        ).fetchall()
        seen = conn.execute(
            "SELECT address, app_seen_at FROM mail_boxes ORDER BY address"
        ).fetchall()
    return messages, seen


def run(app, scenario):
    async def go():
        async with app.app.app.router.lifespan_context(app.app.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                mcp = HttpMcp(client)
                await mcp.start()
                await scenario(mcp)

    asyncio.run(go())


def test_owner_lists_and_sends(app):
    async def scenario(mcp):
        ids = await mcp.call(OWNER, "kb_mail_ids")
        assert_ok(ids, PC)
        assert SERVER in ids[1]["result"]["content"][0]["text"]
        assert_ok(
            await mcp.call(OWNER, "kb_mail_send", send_args("owner message")),
            f"sent to {SERVER} as {PC}",
        )

    run(app, scenario)
    messages, seen = state()
    assert messages == [(PC, SERVER, f"{PC} via claude.ai", "owner message")]
    assert dict(seen)[PC] is not None


def test_a_machine_token_does_not_get_in_here(app, world):
    async def scenario(mcp):
        hello = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {}}
        assert (await mcp.request(world["trader@pc"], "initialize", hello))[0] == 401

    run(app, scenario)


def test_public_mcp_refuses_master(app):
    async def scenario(mcp):
        hello = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {}}
        assert (await mcp.request(MASTER, "initialize", hello))[0] == 401

    run(app, scenario)


@pytest.mark.parametrize("token", [GUEST, UNKNOWN], ids=["guest", "unknown"])
def test_other_identities_cannot_use_mail(app, token):
    async def scenario(mcp):
        assert_refused(await mcp.call(token, "kb_mail_ids"))
        assert_refused(await mcp.call(token, "kb_mail_send", send_args("forbidden")))

    run(app, scenario)
    messages, seen = state()
    assert messages == []
    assert all(stamp is None for _, stamp in seen)


def test_identity_changes_on_the_same_session(app):
    async def scenario(mcp):
        assert_ok(await mcp.call(OWNER, "kb_mail_send", send_args("first")), "sent to")
        assert_refused(await mcp.call(GUEST, "kb_mail_send", send_args("forbidden")))
        assert_ok(await mcp.call(OWNER, "kb_mail_send", send_args("second")), "sent to")
        hello = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {}}
        assert (await mcp.request(MASTER, "initialize", hello))[0] == 401

    run(app, scenario)
    messages, _ = state()
    assert [row[3] for row in messages] == ["first", "second"]
    assert all(row[:3] == (PC, SERVER, f"{PC} via claude.ai") for row in messages)


def test_concurrent_identities_do_not_leak(app):
    async def scenario(mcp):
        for round_no in range(3):
            calls = [
                mcp.call(token, "kb_mail_send", send_args(f"{round_no}-{i}"))
                for i, token in enumerate((OWNER, GUEST, OWNER, GUEST))
            ]
            results = await asyncio.gather(*calls)
            for i, result in enumerate(results):
                if i % 2:
                    assert_refused(result)
                else:
                    assert_ok(result, "sent to")

    run(app, scenario)
    messages, _ = state()
    assert {row[3] for row in messages} == {f"{r}-{i}" for r in range(3) for i in (0, 2)}
    assert all(row[:3] == (PC, SERVER, f"{PC} via claude.ai") for row in messages)


def test_bearer_server_does_not_offer_mail(world, monkeypatch):
    monkeypatch.setattr(settings, "kb_oauth_enabled", False)
    mcp = FastMCP("bearer test", auth=server._build_auth())
    tools_mail.register(mcp)
    mcp.add_middleware(principal_ctx.PrincipalMiddleware())
    monkeypatch.setattr(server, "mcp", mcp)
    app = server.build_app()

    async def scenario():
        async with app.app.app.router.lifespan_context(app.app.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                mcp_client = HttpMcp(client)
                await mcp_client.start(MASTER)
                status, data = await mcp_client.request(MASTER, "tools/list", {})
                assert status == 200
                assert MAIL_TOOLS.isdisjoint(t["name"] for t in data["result"]["tools"])

    asyncio.run(scenario())
