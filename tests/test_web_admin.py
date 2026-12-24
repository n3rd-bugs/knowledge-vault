"""Owner-only web share admin (the Inv. 11 carve-out) — behavior matrix.

Route-shape + confinement assertions live in test_phase6_web.py; this file
covers the surface's behavior: owner grant/revoke round trip (verified through
kbcore.principals and the DB), rw=false hardwiring, the grantee 404 wall
(byte-identical to an unknown path across every method — no admin-existence
oracle), CSRF (missing / garbage / expired / foreign-identity / session-cookie
confusion) and the same-origin defense layer. Real DB in kb_test; Ollama mocked
by conftest.
"""

from __future__ import annotations

import re

import pytest
from starlette.testclient import TestClient

from kbcore import db, principals, project_tokens
from kbcore.config import settings
from kbcore.ingest import ingest
from kbweb import auth

TEST_TOKEN = "kbtest-" + "0" * 32


@pytest.fixture()
def app(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    from kbweb.server import build_app

    return build_app()


@pytest.fixture()
def owner(app):
    c = TestClient(app, base_url="https://testserver")
    assert c.post("/login", data={"token": TEST_TOKEN}).status_code == 200
    return c


def _grantee_client(app, name: str = "mallory", projects: tuple[str, ...] = ()) -> TestClient:
    """A signed-in kbg_ grantee session (login via the real /login route)."""
    _pid, token = principals.create_principal(name, kind="token")
    for p in projects:
        principals.grant(name, p, rw=False)
    c = TestClient(app, base_url="https://testserver")
    assert c.post("/login", data={"token": token}).status_code == 200
    return c


def _csrf_from(page_html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', page_html)
    assert m, "admin page must mint a CSRF token"
    return m.group(1)


def _grants_of(name: str) -> tuple[tuple[str, bool], ...]:
    return {p.name: p for p in principals.list_principals()}[name].grants


# --- owner path ----------------------------------------------------------------


def test_owner_sees_admin_page_and_nav_link(owner):
    ingest("proj-x", "note", "seed", "seed body")
    principals.create_principal("alice", kind="token")
    r = owner.get("/admin")
    assert r.status_code == 200
    assert "alice" in r.text and "proj-x" in r.text
    assert 'action="/admin/grant"' in r.text
    assert 'href="/admin"' in owner.get("/").text, "owner nav shows the admin link"


def test_owner_grant_then_revoke_round_trip(owner):
    ingest("proj-x", "note", "seed", "seed body")
    principals.create_principal("alice", kind="token")
    csrf = _csrf_from(owner.get("/admin").text)

    r = owner.post(
        "/admin/grant",
        data={"name": "alice", "project": "proj-x", "csrf": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    assert _grants_of("alice") == (("proj-x", False),), "grant created, read-only"
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT pg.rw FROM principal_grants pg
            JOIN principals p ON p.id = pg.principal_id
            WHERE p.name = %s AND pg.project = %s
            """,
            ("alice", "proj-x"),
        ).fetchone()
    assert row == (False,), "rw=false persisted in the DB"

    page = owner.get("/admin").text
    assert "read-only" in page and 'action="/admin/revoke"' in page

    r = owner.post(
        "/admin/revoke",
        data={"name": "alice", "project": "proj-x", "csrf": _csrf_from(page)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert _grants_of("alice") == (), "grant removed"


def test_web_grant_is_read_only_even_if_form_lies(owner):
    ingest("proj-x", "note", "seed", "seed body")
    principals.create_principal("alice", kind="token")
    csrf = _csrf_from(owner.get("/admin").text)
    r = owner.post(
        "/admin/grant",
        data={"name": "alice", "project": "proj-x", "csrf": csrf, "rw": "true"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert _grants_of("alice") == (("proj-x", False),), "an injected rw field must be ignored"


def test_a_share_never_takes_a_right_to_write_away(owner):
    """The form knows only "read-only". For somebody who could write, one click on it used to
    end that."""
    ingest("proj-x", "note", "seed", "seed body")
    principals.create_principal("alice", kind="token")
    principals.grant("alice", "proj-x", rw=True)
    csrf = _csrf_from(owner.get("/admin").text)
    form = {"name": "alice", "project": "proj-x", "csrf": csrf}
    assert owner.post("/admin/grant", data=form, follow_redirects=False).status_code == 303
    assert _grants_of("alice") == (("proj-x", True),)


def test_a_machines_token_is_not_for_the_sharing_form(owner):
    """It writes its own project; without that right the machine's sessions go nowhere."""
    ingest("proj-x", "note", "seed", "seed body")
    ingest("proj-y", "note", "seed", "seed body")
    project_tokens.issue("proj-x", machine="laptop")
    principals.create_principal("dev@example.com", kind="google", email="dev@example.com")
    page = owner.get("/admin").text
    form = page.split('action="/admin/grant"')[1].split("</form>")[0]
    assert "dev@example.com" in form and "proj-x@laptop" not in form
    assert "proj-x@laptop" in page, "the list below still shows it"
    for project in ("proj-x", "proj-y"):
        refused = owner.post(
            "/admin/grant",
            data={"name": "proj-x@laptop", "project": project, "csrf": _csrf_from(page)},
        )
        assert refused.status_code == 400 and "a machine&#39;s own token" in refused.text
    assert _grants_of("proj-x@laptop") == (("proj-x", True),)


def test_a_click_does_not_end_a_machines_capture(owner, monkeypatch):
    """There was a revoke button beside the project that a machine sends its sessions to. After
    one click they stayed unsent, and the page could not give the right back."""
    monkeypatch.setattr(settings, "kb_project_groups", "acme=proj-x,proj-y")
    project_tokens.issue("proj-x", machine="laptop")
    page = owner.get("/admin").text
    card = page.split(">proj-x@laptop</h3>")[1].split("</ul>")[0]
    assert card.count('action="/admin/revoke"') == 1, "the other project can be taken away"
    assert "kb principal revoke proj-x@laptop" in card

    def click(name: str, project: str):
        form = {"name": name, "project": project, "csrf": _csrf_from(page)}
        return owner.post("/admin/revoke", data=form, follow_redirects=False)

    refused = click("proj-x@laptop", "proj-x")
    assert refused.status_code == 400 and "kb principal revoke proj-x@laptop" in refused.text
    assert _grants_of("proj-x@laptop") == (("proj-x", True), ("proj-y", False))
    assert click("proj-x@laptop", "proj-y").status_code == 303
    assert _grants_of("proj-x@laptop") == (("proj-x", True),)

    principals.create_principal("alice", kind="token")
    principals.grant("alice", "proj-x", rw=True)
    assert click("alice", "proj-x").status_code == 303
    assert _grants_of("alice") == (), "a person's right to write can be taken away here"


def test_owner_grant_unknown_principal_is_404(owner):
    ingest("proj-x", "note", "seed", "seed body")  # so the page renders a form + CSRF
    principals.create_principal("alice", kind="token")
    csrf = _csrf_from(owner.get("/admin").text)
    r = owner.post("/admin/grant", data={"name": "ghost", "project": "proj-x", "csrf": csrf})
    assert r.status_code == 404  # kbcore NotFound → domain 404 (owner-only surface)
    assert _grants_of("alice") == ()


# --- grantee wall (no oracle) ---------------------------------------------------


def test_grantee_admin_is_byte_identical_404_all_methods(app):
    ingest("proj-a", "note", "seed", "seed body")
    g = _grantee_client(app, projects=("proj-a",))
    ghost = g.get("/definitely-not-a-route")
    assert ghost.status_code == 404
    paths = ("/admin", "/admin/grant", "/admin/revoke", "/admin/principal", "/admin/x/y")
    for path in paths:
        for method in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"):
            r = g.request(method, path)
            assert r.status_code == 404, f"grantee {method} {path} → {r.status_code}"
            if method != "HEAD":
                assert r.content == ghost.content, f"{method} {path} 404 body differs"
            assert r.headers["content-type"] == ghost.headers["content-type"]


def test_grantee_post_cannot_mutate_even_with_owner_csrf(app):
    ingest("proj-a", "note", "seed", "seed body")
    principals.create_principal("alice", kind="token")
    g = _grantee_client(app, name="gm", projects=("proj-a",))
    # Even holding a validly-signed owner-bound CSRF token, a grantee session
    # must be stopped by the identity wall BEFORE any mutation.
    r = g.post(
        "/admin/grant",
        data={"name": "alice", "project": "proj-a", "csrf": auth.issue_csrf(auth.OWNER_IDENTITY)},
    )
    assert r.status_code == 404
    assert _grants_of("alice") == (), "no grant may be created by a grantee session"


def test_grantee_never_sees_admin_link(app):
    ingest("proj-a", "note", "seed", "seed body")
    g = _grantee_client(app, projects=("proj-a",))
    home = g.get("/")
    assert home.status_code == 200
    assert "/admin" not in home.text, "admin chrome leaked to a grantee"


def test_unauthenticated_admin_redirects_like_any_page(app):
    c = TestClient(app, base_url="https://testserver")
    for path, method in (("/admin", "get"), ("/admin/grant", "post"), ("/admin/revoke", "post")):
        r = getattr(c, method)(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/login"


# --- CSRF ----------------------------------------------------------------------


def _grant_attempt(owner, csrf: str | None) -> int:
    data = {"name": "alice", "project": "proj-x"}
    if csrf is not None:
        data["csrf"] = csrf
    return owner.post("/admin/grant", data=data, follow_redirects=False).status_code


@pytest.fixture()
def csrf_world(owner):
    ingest("proj-x", "note", "seed", "seed body")
    principals.create_principal("alice", kind="token")
    return owner


def test_post_without_csrf_rejected(csrf_world):
    assert _grant_attempt(csrf_world, None) == 403
    assert _grant_attempt(csrf_world, "") == 403
    assert _grants_of("alice") == ()


def test_post_with_garbage_csrf_rejected(csrf_world):
    assert _grant_attempt(csrf_world, "garbage-token") == 403
    assert _grants_of("alice") == ()


def test_post_with_expired_csrf_rejected(csrf_world, monkeypatch):
    csrf = _csrf_from(csrf_world.get("/admin").text)
    monkeypatch.setattr(auth, "CSRF_MAX_AGE", -1)  # everything is now expired
    assert _grant_attempt(csrf_world, csrf) == 403
    assert _grants_of("alice") == ()


def test_session_cookie_is_not_a_valid_csrf_token(csrf_world):
    # Distinct itsdangerous salts: the (signed) session cookie must never pass
    # as a CSRF token even though both are signed with the same secret.
    cookie = csrf_world.cookies.get(auth.COOKIE)
    assert cookie
    assert _grant_attempt(csrf_world, cookie) == 403
    assert _grants_of("alice") == ()


def test_csrf_identity_binding_unit():
    assert auth.csrf_ok(auth.issue_csrf(auth.OWNER_IDENTITY), auth.OWNER_IDENTITY)
    assert not auth.csrf_ok(auth.issue_csrf("g:mallory"), auth.OWNER_IDENTITY)
    assert not auth.csrf_ok(None, auth.OWNER_IDENTITY)
    assert not auth.csrf_ok("", auth.OWNER_IDENTITY)


def test_csrf_binds_to_the_exact_grantee_identity():
    """A11-3 findings 13/25: a CSRF token is accepted ONLY for its minting identity.
    Grantee A's token authorizes neither grantee B nor the owner, and vice-versa —
    the binding is what makes the confined web-write routes safe for grantees."""
    alice, bob = auth.grantee_identity("alice", "m1"), auth.grantee_identity("bob", "m1")
    tok_alice = auth.issue_csrf(alice)
    assert auth.csrf_ok(tok_alice, alice), "a grantee's own token must work"
    assert not auth.csrf_ok(tok_alice, bob), "grantee A's token must fail for grantee B"
    assert not auth.csrf_ok(tok_alice, auth.grantee_identity("alice", "m2")), "nor after a rotation"
    assert not auth.csrf_ok(tok_alice, auth.OWNER_IDENTITY), "grantee token must fail for owner"
    tok_owner = auth.issue_csrf(auth.OWNER_IDENTITY)
    assert not auth.csrf_ok(tok_owner, alice), "the owner's token must fail for a grantee"


def test_owner_identity_constant_confined_to_views_admin():
    """Trip-wire (finding 19.5): the OWNER_IDENTITY constant may be referenced by
    the owner-only views_admin, never by the confined grantee-facing views_write —
    which must bind CSRF to the LIVE identity (request.state.identity) only."""
    import inspect

    from kbweb import views_admin, views_write

    assert "OWNER_IDENTITY" not in inspect.getsource(views_write), (
        "views_write must never reference OWNER_IDENTITY — bind to the live identity"
    )
    assert "OWNER_IDENTITY" in inspect.getsource(views_admin), "views_admin binds owner CSRF"


# --- same-origin defense layer ---------------------------------------------------


def test_cross_origin_post_rejected_even_with_valid_csrf(csrf_world):
    csrf = _csrf_from(csrf_world.get("/admin").text)
    for headers in (
        {"origin": "https://evil.example"},
        {"origin": "null"},
        {"referer": "https://evil.example/admin"},
    ):
        r = csrf_world.post(
            "/admin/grant",
            data={"name": "alice", "project": "proj-x", "csrf": csrf},
            headers=headers,
            follow_redirects=False,
        )
        assert r.status_code == 403, f"cross-origin POST passed with {headers}"
    assert _grants_of("alice") == ()

    # the genuine same-origin browser case still works
    r = csrf_world.post(
        "/admin/grant",
        data={"name": "alice", "project": "proj-x", "csrf": csrf},
        headers={"origin": "http://testserver"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert _grants_of("alice") == (("proj-x", False),)
