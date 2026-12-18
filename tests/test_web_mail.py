"""The owner's session-mail page (kbweb.views_mail, Amendment A11-4): pools only, owner only.

Route shape and imports are pinned in test_phase6_web.py and test_web_caps.py; what a pool
DOES is in test_session_mail.py.
"""

from __future__ import annotations

import re

import pytest
from starlette.testclient import TestClient

from kbcore import mail, mail_pools, principals, scope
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


def _post(client, **data):
    page = client.get("/mail").text
    data["csrf"] = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    return client.post("/mail/pools", data=data, follow_redirects=False)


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


def test_a_change_needs_the_csrf_token_and_the_same_origin(owner):
    form = {"action": "create", "name": "x"}
    assert owner.post("/mail/pools", data=form).status_code == 403
    page = owner.get("/mail").text
    form["csrf"] = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    foreign = {"Origin": "https://evil.example"}
    assert owner.post("/mail/pools", data=form, headers=foreign).status_code == 403
    assert mail_pools.list_pools() == []


def test_everyone_else_sees_the_same_404_as_for_an_unknown_page(app):
    _pid, token = principals.create_principal("trader@pc", kind="token", role="reviewer")
    principals.grant("trader@pc", "trader", rw=True)
    grantee = _client(app, token)
    assert 'href="/mail"' not in grantee.get("/").text
    for method in ("GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"):
        for path in ("/mail", "/mail/pools"):
            got = grantee.request(method, path, data={"action": "create", "name": "x"})
            unknown = grantee.request(method, "/no-such-page")
            assert (got.status_code, got.content) == (404, unknown.content), (method, path)
    anonymous = TestClient(app, base_url="https://testserver")
    assert anonymous.get("/mail", follow_redirects=False).status_code == 302
    assert mail_pools.list_pools() == []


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
