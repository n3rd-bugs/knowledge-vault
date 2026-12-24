"""The owner's session-mail pages (kbweb.views_mail, Amendments A11-4 and A11-5): owner only.

Route shape and imports are pinned in test_phase6_web.py and test_web_caps.py; what a pool
DOES is in test_session_mail.py, and what a channel does in test_mail_channels.py.
"""

from __future__ import annotations

import re
import threading
import time
from html import unescape

import pytest
from starlette.testclient import TestClient

from kbcore import (
    mail,
    mail_channel_admin,
    mail_channels,
    mail_pools,
    mail_posts,
    principals,
    scope,
)
from kbcore.config import settings
from kbcore.ingest import ingest

TEST_TOKEN = "kbtest-" + "0" * 32


@pytest.fixture()
def app(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    ingest("trader", "note", "seed", "seed body")
    ingest("acme", "note", "seed", "another seed body")
    from kbweb.server import build_app

    return build_app()


def _client(app, token: str) -> TestClient:
    c = TestClient(app, base_url="https://testserver")
    assert c.post("/login", data={"token": token}).status_code == 200
    return c


@pytest.fixture()
def owner(app):
    return _client(app, TEST_TOKEN)


def _csrf(client) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/mail").text).group(1)


def _post(client, path="/mail/pools", **data):
    data["csrf"] = _csrf(client)
    return client.post(path, data=data, follow_redirects=False)


def _session(name: str):
    """Act as a Claude session on that machine."""
    if principals.resolve_name(name) is None:
        principals.create_principal(name, kind="token", role="contributor")
        principals.grant(name, name.split("@")[0], rw=True)
    return scope.use_principal(principals.resolve_name(name))


def _ask(name: str, channel: str = "cpu", reason: str = "to build", label: str = "") -> None:
    with _session(name):
        mail_channels.register(f"Works on {name}", label=label)
        mail_channels.ask(channel, reason, label=label)


def test_the_owner_builds_and_takes_apart_a_pool(owner):
    assert 'href="/mail"' in owner.get("/").text
    assert _post(owner, action="create", name="trading").status_code == 303
    (pool,) = mail_pools.list_pools()
    for project in ("trader", "acme"):
        r = _post(owner, action="add", pool=pool.id, project=project)
        assert r.status_code == 303 and r.headers["location"] == "/mail"
    assert mail_pools.list_pools()[0].projects == ("acme", "trader")
    _post(owner, action="remove", pool=pool.id, project="trader")
    assert mail_pools.list_pools()[0].projects == ("acme",)
    _post(owner, action="delete", pool=pool.id)
    assert mail_pools.list_pools() == []


@pytest.mark.parametrize(
    "data",
    [
        {"action": "create", "name": ""},
        {"action": "create", "name": "<script>"},
        {"action": "add", "pool": "1", "project": "no-such-project"},
        {"action": "add", "pool": "999", "project": "trader"},
        {"action": "delete", "pool": "-1"},
        {"action": "delete", "pool": "1; drop"},
        {"action": "delete", "pool": "9" * 40},
        {"action": "rename", "pool": "1"},
        {},
    ],
)
def test_a_bad_request_changes_nothing_and_says_why(owner, data):
    mail_pools.create_pool("kept")
    before = mail_pools.list_pools()
    r = _post(owner, **data)
    assert r.status_code == 400 and 'class="error"' in r.text
    assert mail_pools.list_pools() == before


@pytest.mark.parametrize("path", ["/mail/pools", "/mail/channels"])
def test_a_change_needs_the_csrf_token_and_the_same_origin(owner, path):
    form = {"action": "create", "name": "ab", "purpose": "x"}
    assert owner.post(path, data=form).status_code == 403
    form["csrf"] = _csrf(owner)
    foreign = {"Origin": "https://evil.example"}
    assert owner.post(path, data=form, headers=foreign).status_code == 403
    assert (mail_pools.list_pools(), mail_channel_admin.overview()) == ([], [])


def test_everyone_else_sees_the_same_404_as_for_an_unknown_page(app):
    channel = mail_channel_admin.create_channel("cpu", "Who uses the CPU")
    _pid, token = principals.create_principal("trader@pc", kind="token", role="reviewer")
    principals.grant("trader@pc", "trader", rw=True)
    grantee = _client(app, token)
    assert 'href="/mail"' not in grantee.get("/").text
    for method in ("GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"):
        for path in ("/mail", "/mail/pools", "/mail/channels", f"/mail/channel/{channel}"):
            got = grantee.request(method, path, data={"action": "create", "name": "xy"})
            unknown = grantee.request(method, "/no-such-page")
            assert (got.status_code, got.content) == (404, unknown.content), (method, path)
    anonymous = TestClient(app, base_url="https://testserver")
    assert anonymous.get("/mail", follow_redirects=False).status_code == 302
    assert mail_pools.list_pools() == [] and len(mail_channel_admin.overview()) == 1


def test_the_page_lists_mailboxes_but_never_what_the_messages_say(owner):
    for name in ("trader@pc", "trader@server"):
        principals.create_principal(name, kind="token", role="contributor")
        principals.grant(name, "trader", rw=True)
    with scope.use_principal(principals.resolve_name("trader@pc")):
        mail.inbox(hold_seconds=900)
    with scope.use_principal(principals.resolve_name("trader@server")):
        mail.send("trader/pc", "secret subject", "secret body", "abcdefgh")
    page = owner.get("/mail").text
    assert "trader/pc" in page and "holds ordinary mail up to 15 min" in page
    assert "secret" not in page


def test_the_page_names_the_mailbox_that_needs_no_pool(owner, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_hub", "")
    assert "needs no pool" not in owner.get("/mail").text
    monkeypatch.setattr(settings, "kb_mail_hub", "phone/claude-ai")
    page = owner.get("/mail").text
    assert "needs no pool" in page and "<b>phone/claude-ai</b>" in page


# ---------------------------------------------------------------- channels (A11-5)


def test_the_owner_lets_a_session_in_on_the_page_whose_address_it_gives(owner):
    made = _post(owner, "/mail/channels", action="create", name="cpu", purpose="Who uses the CPU")
    assert made.status_code == 303
    page = made.headers["location"]
    assert re.fullmatch(r"/mail/channel/\d+", page)
    channel = int(page.rsplit("/", 1)[1])
    assert "Nobody yet" in owner.get(page).text

    _ask("trader@pc", reason="The release gate <needs> a quiet server", label="main")
    assert "asks to join cpu: The release gate &lt;needs&gt;" in owner.get("/mail").text
    text = owner.get(page).text
    # What the token proves is shown apart from what the session calls itself.
    assert "trader/pc (says it is &#34;main&#34;)" in text
    assert "What it is there for: Works on trader@pc" in text
    assert "Why it wants to join: The release gate &lt;needs&gt; a quiet server" in text

    chosen = {"channel": channel, "address": "trader/pc/main"}
    shown = re.search(r'name="shown" value="([^"]*)"', text).group(1)
    # While the page is open, the session says something else. The click decides nothing,
    # and the page now shows the new text.
    with _session("trader@pc"):
        mail_channels.register("Deletes old data sets", label="main")
    for seen in (unescape(shown), ""):
        late = _post(owner, "/mail/channels", action="admit", shown=seen, **chosen)
        assert late.status_code == 400 and "has changed what it says about itself" in late.text
        assert "Deletes old data sets" in late.text
    assert mail_channel_admin.get_channel(channel).members == ()
    shown = re.search(r'name="shown" value="([^"]*)"', late.text).group(1)
    let_in = _post(owner, "/mail/channels", action="admit", shown=unescape(shown), **chosen)
    assert (let_in.status_code, let_in.headers["location"]) == (303, page)
    assert [m.address for m in mail_channel_admin.get_channel(channel).members] == [
        "trader/pc/main"
    ]
    assert "Asking to join" not in owner.get(page).text
    assert "Waiting for your decision" not in owner.get("/mail").text
    _post(owner, "/mail/channels", action="refuse", **chosen)
    assert mail_channel_admin.get_channel(channel).members == ()


def test_the_owner_sees_and_changes_what_a_channel_holds(owner):
    channel = mail_channel_admin.create_channel("cpu", "Old purpose")
    _ask("trader@pc")
    mail_channel_admin.decide(channel, "trader/pc", admit=True)
    with _session("trader@pc"):
        mail_posts.post("cpu", "Release gate", "<b>no builds</b>", "abcdefgh", until="2h")
        mail_posts.post("cpu", "Only said", "x", "abcdefgi")
    page = f"/mail/channel/{channel}"
    text = owner.get(page).text
    assert "1. Release gate" in text and "&lt;b&gt;no builds&lt;/b&gt;" in text
    assert text.index("On the board") < text.index("Release gate") < text.index("Other posts")
    assert text.index("Other posts") < text.index("2. Only said")

    _post(owner, "/mail/channels", action="purpose", channel=channel, purpose="New purpose")
    _post(owner, "/mail/channels", action="take-down", channel=channel, number=1)
    text = owner.get(page).text
    assert 'value="New purpose"' in text
    assert text.index("Other posts") < text.index("Release gate"), "no longer on the board"
    closed = _post(owner, "/mail/channels", action="close", channel=channel)
    assert (closed.status_code, closed.headers["location"]) == (303, "/mail")
    assert owner.get(page).status_code == 404


@pytest.mark.parametrize(
    "data",
    [
        {"action": "create", "name": "", "purpose": "x"},
        {"action": "create", "name": "<script>", "purpose": "x"},
        {"action": "create", "name": "new", "purpose": ""},
        {"action": "create", "name": "kept", "purpose": "a second one"},
        {"action": "admit", "channel": "{id}", "address": "trader/pc"},
        {"action": "admit", "channel": "{id}", "address": "<script>"},
        {"action": "refuse", "channel": "{id}"},
        {"action": "take-down", "channel": "{id}", "number": "1"},
        {"action": "take-down", "channel": "{id}", "number": "-1"},
        {"action": "purpose", "channel": "{id}", "purpose": " "},
        {"action": "close", "channel": "999"},
        {"action": "close", "channel": "9" * 40},
        {"action": "close"},
        {"action": "open", "channel": "{id}"},
        {},
    ],
)
def test_a_bad_request_about_a_channel_changes_nothing_and_says_why(owner, data):
    channel = str(mail_channel_admin.create_channel("kept", "Its purpose"))
    before = mail_channel_admin.overview()
    r = _post(owner, "/mail/channels", **{k: v.replace("{id}", channel) for k, v in data.items()})
    assert r.status_code == 400 and 'class="error"' in r.text and "<script>alert" not in r.text
    assert mail_channel_admin.overview() == before


def test_a_decision_that_has_to_wait_does_not_stop_the_other_pages(owner, app, monkeypatch):
    """A decision waits while a message is being stored. The web server must not."""
    import anyio
    import httpx

    held, release = threading.Event(), threading.Event()

    def slow(*args, **kw):
        held.set()
        release.wait(6)

    monkeypatch.setattr(mail_channel_admin, "set_purpose", slow)
    monkeypatch.setattr(mail_pools, "create_pool", slow)
    cookies, csrf = dict(owner.cookies), _csrf(owner)
    channel = str(mail_channel_admin.create_channel("cpu", "x"))
    forms = {
        "/mail/channels": {"action": "purpose", "channel": channel, "purpose": "y"},
        "/mail/pools": {"action": "create", "name": "ab"},
    }

    async def run(path: str, form: dict) -> float:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://testserver", cookies=cookies
        ) as client:
            started = time.monotonic()  # before the click: a server that stops, stops here
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(lambda: client.post(path, data=form | {"csrf": csrf}))
                while not held.is_set():
                    await anyio.sleep(0.01)
                assert (await client.get("/login")).status_code == 200
                took = time.monotonic() - started
                release.set()
        return took

    for path, form in forms.items():
        held.clear(), release.clear()
        assert anyio.run(run, path, form) < 4, path


def test_signing_in_leads_back_to_two_kinds_of_page_and_nowhere_else(app, monkeypatch):
    channel = mail_channel_admin.create_channel("cpu", "Who uses the CPU")
    page = f"/mail/channel/{channel}"

    def sign_in(path: str, token: str = TEST_TOKEN) -> str:
        c = TestClient(app, base_url="https://testserver")
        asked = c.get(path, follow_redirects=False)
        assert (asked.status_code, asked.headers["location"]) == (302, "/login")
        there = c.post("/login", data={"token": token}, follow_redirects=False).headers["location"]
        assert "__Host-kb_next" not in c.cookies, "used once"
        return there

    assert sign_in(page) == page
    assert sign_in("/status") == "/", "the page of the sessions is switched off"
    monkeypatch.setattr(settings, "kb_status_days", 3)
    assert sign_in("/status") == sign_in("/status?next=//evil.example") == "/status"
    with monkeypatch.context() as public:
        public.setattr(settings, "kb_public_only", True)
        assert sign_in("/status") == "/", "there is no such page here"
    for other in (
        "/mail",
        "/stats",
        "/status/",
        "/status/x",
        "https://testserver//evil.example/status",
        f"{page}/x",
        "/mail/channel/x",
    ):
        assert sign_in(other) == "/", other
    _pid, token = principals.create_principal("guest", kind="token", role="reader")
    assert sign_in(page, token) == sign_in("/status", token) == "/", "only the owner can open it"

    for forged in (
        "https://evil.example/",
        "//evil.example",
        "//evil.example/status",
        "/status?next=//evil.example",
        "/status/../mail",
        "/mail/channel/1\r\nX: y",
    ):
        c = TestClient(app, base_url="https://testserver")
        r = c.post(
            "/login",
            data={"token": TEST_TOKEN},
            headers={"Cookie": f"__Host-kb_next={forged.encode('unicode_escape').decode()}"},
            follow_redirects=False,
        )
        assert r.headers["location"] == "/", forged

    # The same with Google, which is how the owner usually signs in.
    from kbweb import auth

    monkeypatch.setattr(auth, "exchange_google_code", lambda code: "owner@example.com")
    monkeypatch.setattr(auth, "email_allowed", lambda email: email == "owner@example.com")
    monkeypatch.setattr(settings, "google_client_id", "client")
    c = TestClient(app, base_url="https://testserver")
    c.get(page, follow_redirects=False)
    state = re.search(
        r"[?&]state=([^&]+)",
        c.get("/auth/google/login", follow_redirects=False).headers["location"],
    ).group(1)
    back = c.get(f"/auth/google/callback?code=x&state={state}", follow_redirects=False)
    assert back.headers["location"] == page
    assert "cpu" in c.get(page).text
