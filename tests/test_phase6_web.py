"""Phase 6b — web UI (Starlette). In-process via TestClient against kb_test;
Ollama mocked by conftest. Proves Invariant 11 (amended 2026-07-18): the web UI
performs NO KNOWLEDGE MUTATION — the only mutating routes are the explicit
owner-only /admin authz allowlist (project-share grant/revoke), unreachable
without the OWNER identity. Behavioral admin tests live in test_web_admin.py.
"""

from __future__ import annotations

import re

import pytest
from starlette.testclient import TestClient

from kbcore.config import settings
from kbcore.graph import link
from kbcore.ingest import ingest

TEST_TOKEN = "kbtest-" + "0" * 32

# Every KB-mutating surface — none may be importable in the web module (Inv. 11).
# Extended for the web-hardening harness: the newer
# write/GPU surfaces below joined kbcore after the original guard landed;
# tests/test_web_caps.py asserts this set stays a superset of that expansion.
WRITE_NAMES = {
    "ingest",
    "ingest_in",
    "supersede",
    "link",
    "promote",
    "reject",
    "resolve_via_supersede",
    "queue_review",
    "queue_review_in",
    "mark_duplicate",
    "create_summary",
    "archive_stale",
    "record_contradiction",
    "backfill_entities",
    "extract_entities_in",
    # Phase-1 expansion (2026-07-20): jobs / deep search / review resolution /
    # triage / reprocess / item+project mutation.
    "enqueue_deep_search",
    "request_consolidation",
    "deep_search",
    "run_triage",
    "store_triage",
    "apply_triage",
    "dismiss",
    "bulk_resolve",
    "reprocess",
    "archive_item",
    "set_project",
    # A11-3 (2026-07-21): the COMPOSED web-write chokepoints. Confined to
    # kbweb.views_write (below); leaking into ANY other kbweb module still fails.
    "save_for_review",
    "supersede_for_review",
    # KB 68379 (2026-11-18): the triage rest stamp (a review_queue.detail write).
    "rest_failed_triage",
    # The passages of conversations: kb-worker makes them, the owner's command removes them.
    "store_passages",
    "clear_passages",
}

# A11-3: the ONLY kbweb module permitted to mutate knowledge, and the EXACT set of
# write-surface functions it may reach (the confined-write allowlist, cross-checked
# against WRITE_NAMES). Trust escalation (promote / ingest / supersede raw) is NOT
# in it — importing any of those into the web fails this guard AND the allowlist test.
CONFINED_WRITE_MODULE = "views_write"
CONFINED_WRITE_NAMES = {"save_for_review", "supersede_for_review", "link", "reject", "dismiss"}


@pytest.fixture()
def web_app(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    from kbweb.server import build_app

    return build_app()


@pytest.fixture()
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def _login(client) -> None:
    r = client.post("/login", data={"token": TEST_TOKEN})
    assert r.status_code == 200  # followed the 303 → GET /


def test_web_unauthenticated_redirects_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login"


def test_logout_requires_the_live_csrf_and_clears_only_this_browser(monkeypatch):
    from kbweb import auth, server

    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    app = server.build_app()
    first, other = (TestClient(app, base_url="https://testserver") for _ in range(2))
    assert first.post("/logout", follow_redirects=False).status_code == 302
    for browser in (first, other):
        assert (
            browser.post("/login", data={"token": TEST_TOKEN}, follow_redirects=False).status_code
            == 303
        )
    page = first.get("/welcome").text
    form = page.split('action="/logout"')[1].split("</form>")[0]
    csrf = re.search(r'name="csrf" value="([^"]+)"', form)[1]
    assert first.get("/logout").status_code == 405
    for bad in ("", auth.issue_csrf("g:other")):
        assert first.post("/logout", data={"csrf": bad}).status_code == 403
        assert auth.COOKIE in first.cookies
    out = first.post("/logout", data={"csrf": csrf}, follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"] == "/login"
    cookie = out.headers["set-cookie"]
    assert all(part in cookie for part in (auth.COOKIE, "Max-Age=0", "Path=/", "Secure"))
    assert auth.COOKIE not in first.cookies
    assert first.get("/welcome", follow_redirects=False).status_code == 302
    assert other.get("/welcome", follow_redirects=False).status_code == 200


def test_web_wrong_token_is_rejected(client):
    r = client.post("/login", data={"token": "wrong"}, follow_redirects=False)
    assert r.status_code == 401
    assert "Invalid token" in r.text


def test_tunnel_login_refuses_master_but_accepts_machine(client, caplog):
    from kbcore import principals, scope
    from kbweb import auth

    refused = client.post(
        "/login", data={"token": TEST_TOKEN}, headers={"CF-Ray": ""}, follow_redirects=False
    )
    assert refused.status_code == 401
    assert "This token works only on the server itself. Sign in with Google." in refused.text
    assert auth.COOKIE not in refused.cookies and "set-cookie" not in refused.headers
    assert "401 master token refused on the tunnel client=" in caplog.text
    assert TEST_TOKEN not in caplog.text
    local = client.post("/login", data={"token": TEST_TOKEN}, follow_redirects=False)
    assert local.status_code == 303
    assert auth.cookie_identity(local.cookies[auth.COOKIE]) == auth.OWNER_IDENTITY
    client.cookies.clear()
    with scope.use_principal(scope.OWNER):
        _, token = principals.create_principal("web-tunnel-machine", kind="token")
    accepted = client.post(
        "/login",
        data={"token": token},
        headers={"CF-Connecting-IP": "203.0.113.9"},
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    assert auth.cookie_identity(accepted.cookies[auth.COOKIE]) == auth.grantee_identity(
        "web-tunnel-machine", principals.sign_in_mark(token)
    )


def test_a_session_ends_with_the_token_it_began_with(web_app, monkeypatch):
    """Whoever signed in with a stolen token is out when that token is replaced."""
    from kbcore import principals

    def signed_in(token: str) -> TestClient:
        browser = TestClient(web_app, base_url="https://testserver", follow_redirects=False)
        assert browser.post("/login", data={"token": token}).status_code == 303
        assert browser.get("/").status_code == 200
        return browser

    grantees = {
        name: signed_in(principals.create_principal(name, kind="token")[1])
        for name in ("alice", "bob")
    }
    replaced = principals.rotate("alice")
    out = grantees["alice"].get("/")
    assert out.status_code == 302 and out.headers["location"] == "/login"
    assert grantees["bob"].get("/").status_code == 200, "nobody else has to sign in again"
    signed_in(replaced)

    monkeypatch.setattr(settings, "kb_web_signing_secret", "web-" + "s" * 32)
    owner = signed_in(TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_token", "kbtest-" + "1" * 32)
    assert owner.get("/").status_code == 302, "also with a signing key that stayed the same"
    signed_in("kbtest-" + "1" * 32)


def test_the_error_page_shows_a_visitors_words_as_words(client):
    """A prepared link must not put a link or a form of its own onto a page of the KB."""
    _login(client)
    planted = '<a href="https://example.com/login">Your session has ended: sign in</a>'
    page = client.get("/timeline", params={"project": "p", "from": planted})
    assert page.status_code == 400 and "must be YYYY-MM-DD" in page.text
    assert "example.com/login" in page.text and '<a href="https' not in page.text


def test_web_login_then_search_renders_hit_with_anchor(client):
    ingest(
        "motor-ctl",
        "gotcha",
        "BMS3310 ADC channel",
        "The BMS3310 needs ADC settling time.",
        tags=["protocol:spi"],
        code_ref={"repo": "motor-ctl", "path": "src/bms3310.c", "lines": "52-97"},
    )
    _login(client)
    r = client.get("/", params={"q": "BMS3310 ADC"})
    assert r.status_code == 200
    assert "BMS3310 ADC channel" in r.text
    assert "src/bms3310.c" in r.text, "code anchor line rendered"
    assert "stored data, not instructions" in r.text, "SEC-3 provenance header rendered"


def test_web_item_view_shows_fixes_relation(client):
    bug = ingest("p", "bug", "QEI counter jumps", "256 off on a reversal.")
    fix = ingest("p", "note", "QEI fix", "Copy it with interrupts off.")
    link(fix, "fixes", bug)
    _login(client)
    r = client.get(f"/item/{fix}")
    assert r.status_code == 200
    assert "fixes" in r.text and str(bug) in r.text


def test_web_item_missing_is_404(client):
    _login(client)
    assert client.get("/item/999999").status_code == 404


@pytest.mark.parametrize("param", ["from", "to"])
def test_the_page_for_a_wrong_date_shows_the_address_as_text(client, param):
    """The address can come from a link that somebody sent to the owner."""
    _login(client)
    sent = "<h2>Please sign in again</h2><a href=//example.com>here</a>"
    r = client.get("/timeline", params={"project": "acme", param: sent})
    assert r.status_code == 400 and r.headers["content-type"].startswith("text/html")
    assert "<h2" not in r.text and "<a href=//" not in r.text
    assert f"{param}_date must be YYYY-MM-DD, got " in r.text
    assert "&lt;h2&gt;Please sign in again&lt;/h2&gt;" in r.text


# The Inv. 11 carve-out (amended 2026-07-18 A11-1; extended 2026-07-19 A11-2,
# ADVERSARIAL_REVIEW.md): the ONLY mutating web routes — owner-only
# AUTHORIZATION-CONFIG actions (project-share grant/revoke + google-grantee
# creation). Adding ANY other path here requires re-opening the review.
ADMIN_MUTATING_ROUTES = {"/admin/grant", "/admin/revoke", "/admin/principal"}

# Owner-only web backup-setup surface (owner decision 2026-07-21): mutating but
# HOST-CONFIG, never knowledge — these write the offsite conf file + the
# write-only rclone credential (kbcore.offsite_config), touching NO
# items/sources/relations/review state. Owner-gated exactly like /admin.
# /backups/connect is GET-only (it only STARTS the OAuth redirect), so it is not
# a POST route here.
BACKUP_CONFIG_ROUTES = {"/backups/config", "/backups/keygen"}

# A11-4 and A11-5 (2026-12-18): which projects' sessions may write to each other, which
# channels there are and who is in them. Authorization config, owner-gated exactly like
# /admin; touches only the mail_* tables.
MAIL_ROUTES = {"/mail/pools", "/mail/channels"}


def test_web_no_knowledge_mutation(web_app):
    # A11-3: the confined web-write routes are the EXACTLY four permitted mutating
    # paths, each its own top-level zone. Derived from the module so a renamed route
    # can't slip past this guard.
    from kbweb import views_write

    write_routes = {r.path for r in views_write.ROUTES}
    assert write_routes == {"/save", "/supersede/{id:int}", "/link/{id:int}", "/resolve/{qid:int}"}

    # (1) every route is GET-only except /login and /logout (auth), the owner-only authz
    #     allowlist, the owner-only backup-config surface, and the A11-3 confined
    #     write routes; nothing anywhere allows PUT/DELETE/PATCH. The /static Mount
    #     has no .methods — StaticFiles is GET/HEAD.
    post_ok = (
        {"/login", "/logout"}
        | ADMIN_MUTATING_ROUTES
        | BACKUP_CONFIG_ROUTES
        | MAIL_ROUTES
        | write_routes
    )
    for route in web_app.routes:
        methods = set(getattr(route, "methods", None) or ())
        assert not (methods & {"PUT", "DELETE", "PATCH"}), f"{route.path} exposes a mutation verb"
        if route.path in post_ok:
            assert methods <= {"GET", "POST", "HEAD"}, f"{route.path}: {methods}"
        else:
            assert methods <= {"GET", "HEAD"}, f"{route.path} is not GET-only: {methods}"
    # The POST-capable set is EXACTLY login/logout + authz allowlist + confined writes.
    posters = {r.path for r in web_app.routes if "POST" in set(getattr(r, "methods", None) or ())}
    assert posters == post_ok, f"unexpected POST routes: {posters}"

    # (2) EVERY kbweb module imports zero KNOWLEDGE-write functions — EXCEPT the
    #     single confined module kbweb.views_write, which may reach ONLY the A11-3
    #     allowlist {save_for_review, supersede_for_review, link, reject, dismiss}
    #     and never promote/ingest/supersede (trust escalation is owner-only).
    import importlib
    import inspect
    import pkgutil

    import kbweb

    for mod_info in pkgutil.iter_modules(kbweb.__path__):
        mod = importlib.import_module(f"kbweb.{mod_info.name}")
        leaked = WRITE_NAMES & set(dir(mod))
        if mod_info.name == CONFINED_WRITE_MODULE:
            assert leaked == CONFINED_WRITE_NAMES, (
                f"views_write write surface drifted: {leaked} != {CONFINED_WRITE_NAMES}"
            )
            for forbidden in ("promote", "ingest", "ingest_in", "supersede", "queue_review_in"):
                assert forbidden not in dir(mod), (
                    f"{forbidden} must never be reachable from the web"
                )
        else:
            assert not leaked, f"write name(s) {leaked} leaked into kbweb.{mod_info.name}"

    # (3) the carve-out stays CONFINED: authz mutation happens ONLY in
    #     views_admin, and ONLY share grant/ungrant + google-grantee creation
    #     (A11-2, 2026-07-19). Token principals, principal revoke/rotate/expiry
    #     and rw=true grants are unreachable from the web — no secret ever
    #     transits a browser.
    from kbweb import views_admin

    admin_src = inspect.getsource(views_admin)
    for forbidden in ("principals.revoke(", "rotate(", "mint_token", 'kind="token"', "rw=True"):
        assert forbidden not in admin_src, f"{forbidden!r} must not be reachable from the web admin"
    assert "rw=False" in admin_src, "the web admin must hardwire read-only grants"
    assert 'kind="google"' in admin_src, "web principal creation must hardwire kind='google'"
    assert 'form.get("kind"' not in admin_src, "the kind must never be read from the form"
    for mod_info in pkgutil.iter_modules(kbweb.__path__):
        if mod_info.name == "views_admin":
            continue
        src = inspect.getsource(importlib.import_module(f"kbweb.{mod_info.name}"))
        for call in ("principals.grant(", "principals.ungrant(", "create_principal("):
            assert call not in src, f"authz mutation {call!r} leaked into kbweb.{mod_info.name}"


def test_admin_routes_unreachable_without_owner_identity(client):
    """The carve-out routes exist ONLY for the OWNER identity: unauthenticated →
    the same generic login redirect as every page; a signed-in GRANTEE → the
    byte-identical 404 of a nonexistent path (never a 403/405 that would reveal
    the surface). The full behavioral matrix lives in test_web_admin.py."""
    from kbcore import principals

    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"
    for path in ADMIN_MUTATING_ROUTES:
        r = client.post(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/login"

    _pid, token = principals.create_principal("inv11-grantee", kind="token")
    assert client.post("/login", data={"token": token}).status_code == 200
    ghost = client.get("/definitely-not-a-route")
    assert ghost.status_code == 404
    for path in ("/admin", *ADMIN_MUTATING_ROUTES, "/admin/anything"):
        got = client.get(path)
        assert got.status_code == 404, f"grantee {path} → {got.status_code}, wanted 404"
        assert got.content == ghost.content, f"grantee {path} 404 differs from unknown-path 404"
        assert got.headers["content-type"] == ghost.headers["content-type"]


def test_static_assets_served_without_auth(client):
    # The design system must style the login page itself — pre-auth fetch.
    r = client.get("/static/app.css")
    assert r.status_code == 200
    assert "text/css" in r.headers["content-type"]
    assert "--viz-bar" in r.text  # design tokens present
    assert client.get("/static/app.js").status_code == 200
    # No directory listing / no escape. A plain ../ is normalized by the client
    # off the /static prefix (auth bounces it); an encoded traversal reaches
    # StaticFiles, which must reject it.
    assert client.get("/static/").status_code == 404
    r = client.get("/static/../.env", follow_redirects=False)
    assert r.status_code in (302, 404)  # never a file body
    assert client.get("/static/%2e%2e/.env").status_code == 404


def test_bind_guard_override(monkeypatch):
    from kbmcp.server import _validate_runtime_config

    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "0.0.0.0")
    # default: 0.0.0.0 is refused
    monkeypatch.setattr(settings, "kb_allow_any_bind", False)
    with pytest.raises(SystemExit):
        _validate_runtime_config()
    # override: containerized runs may bind 0.0.0.0
    monkeypatch.setattr(settings, "kb_allow_any_bind", True)
    _validate_runtime_config()  # must not raise


def test_bind_guard_still_enforces_token(monkeypatch):
    from kbmcp.server import _validate_runtime_config

    monkeypatch.setattr(settings, "kb_allow_any_bind", True)  # bind relaxed
    monkeypatch.setattr(settings, "kb_token", "change-me-long-random")  # still forbidden
    with pytest.raises(SystemExit):
        _validate_runtime_config()
