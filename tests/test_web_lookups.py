"""kbweb.lookups — the web UI's credential lookups run off the event loop and fail
fast: with kb-db down, a grantee request or a kbg_ login is a quick constant 503,
not a 60 s connect retry that also holds every other request on the loop.
Real DB (kb_test) to mint and sign in a grantee; the outage is a patched connect.
"""

from __future__ import annotations

import time

import psycopg
import pytest
from starlette.testclient import TestClient

from kbcore import db, principals
from kbcore.config import settings

TEST_TOKEN = "kbtest-" + "0" * 32


@pytest.fixture()
def app(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    from kbweb.server import build_app

    return build_app()


def _db_goes_down(monkeypatch) -> list[str]:
    calls: list[str] = []

    def refuse(url, **kw):
        calls.append(url)
        raise psycopg.OperationalError(
            'connection failed: connection to server at "172.26.0.5", port 5432 failed: '
            "Connection refused"
        )

    monkeypatch.setattr(db.psycopg, "connect", refuse)
    monkeypatch.setattr(settings, "kb_db_connect_retry_secs", 60.0)
    return calls


def _assert_fast_503(response, started: float) -> None:
    assert time.monotonic() - started < 5, "the 60 s connect retry must not apply"
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.text == "Service Unavailable"
    assert "172.26" not in response.text


def test_a_grantee_session_gets_a_fast_503_while_the_db_is_down(app, monkeypatch):
    _pid, token = principals.create_principal("web-reader", kind="token")
    c = TestClient(app, base_url="https://testserver")
    assert c.post("/login", data={"token": token}).status_code == 200
    principals._clear_cache()
    calls = _db_goes_down(monkeypatch)
    started = time.monotonic()
    _assert_fast_503(c.get("/", follow_redirects=False), started)
    assert len(calls) == 1, "one refused connect, no retry loop"


def test_a_token_login_with_the_db_down_is_a_fast_503(app, monkeypatch):
    calls = _db_goes_down(monkeypatch)
    c = TestClient(app, base_url="https://testserver")
    started = time.monotonic()
    _assert_fast_503(c.post("/login", data={"token": "kbg_" + "Z" * 43}), started)
    assert len(calls) == 1


def test_google_round_trips_cannot_take_the_db_lookup_slots():
    """The Google callback is reachable before any login: slow exchanges must not
    stall grantee session checks, so they run in slots of their own."""
    import threading

    import anyio

    from kbweb import lookups

    release = threading.Event()

    async def scenario():
        async with anyio.create_task_group() as tg:
            for _ in range(lookups._SLOTS):  # fill every Google slot with a stuck call
                tg.start_soon(lookups.google_call, release.wait, 10)
            await anyio.sleep(0.05)
            with anyio.fail_after(2):  # ...and a DB lookup still gets a slot at once
                assert await lookups.off_loop(lambda: "resolved") == "resolved"
            release.set()

    anyio.run(scenario)


@pytest.mark.parametrize(
    ("path", "slow", "form"),
    [
        (
            "/save",
            "kbweb.views_write.save_for_review",
            {"project": "p", "type": "note", "title": "t", "body": "b"},
        ),
        ("/supersede/1", "kbweb.views_write.supersede_for_review", {"new_body": "b"}),
        ("/link/1", "kbweb.views_write.link", {"rel": "fixes", "dst_id": "2"}),
        ("/resolve/1", "kbweb.views_write.dismiss", {"action": "dismiss"}),
        ("/admin/grant", "kbweb.views_admin.list_projects", {"name": "x", "project": "p"}),
        ("/admin/revoke", "kbcore.principals.ungrant", {"name": "x", "project": "p"}),
        (
            "/admin/principal",
            "kbcore.principals.create_principal",
            {"name": "x", "email": "x@example.com"},
        ),
        ("/backups/config", "kbcore.offsite_config.read_status", {"enabled": "off"}),
        ("/backups/keygen", "kbcore.offsite_config.generate_age_keypair", {}),
        ("/mail/pools", "kbcore.mail_pools.create_pool", {"action": "create", "name": "x"}),
    ],
)
def test_a_slow_form_does_not_stop_the_other_pages(app, monkeypatch, path, slow, form):
    """One save that waited for the embedder held up every page of everybody."""
    import threading

    import anyio
    import httpx

    from kbcore.errors import InvalidOperation
    from kbweb import auth

    started, release = threading.Event(), threading.Event()
    in_time: list[bool] = []

    def stuck(*_args, **_kwargs):
        started.set()
        in_time.append(release.wait(10))
        raise InvalidOperation("enough")

    browser = TestClient(app, base_url="https://testserver")
    assert browser.post("/login", data={"token": TEST_TOKEN}).status_code == 200
    monkeypatch.setattr(slow, stuck)

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://testserver",
            cookies=dict(browser.cookies),
        ) as client:
            async with anyio.create_task_group() as tg:
                sent = {**form, "csrf": auth.issue_csrf(auth.OWNER_IDENTITY)}
                tg.start_soon(lambda: client.post(path, data=sent))
                with anyio.fail_after(8):
                    while not started.is_set():
                        await anyio.sleep(0.01)
                    assert (await client.get("/login")).status_code == 200
                release.set()

    anyio.run(scenario)
    assert in_time == [True], "the other page was answered while the form was still at work"


def test_the_owner_gate_needs_no_database(app, monkeypatch):
    """The owner cookie resolves inline: through the gate to a route-less path
    (the router's own 404) without a single connect attempt."""
    c = TestClient(app, base_url="https://testserver")
    assert c.post("/login", data={"token": TEST_TOKEN}).status_code == 200
    calls = _db_goes_down(monkeypatch)
    assert c.get("/no-such-zone", follow_redirects=False).status_code == 404
    assert calls == []
