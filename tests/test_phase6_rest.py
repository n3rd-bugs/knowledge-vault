"""Phase 6a — REST facade (FastAPI). In-process ASGI via Starlette TestClient
against kb_test; Ollama mocked by conftest. Auth reuses kb-mcp's bearer.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from kbcore.config import settings
from kbcore.ingest import ingest

TEST_TOKEN = "kbtest-" + "0" * 32
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture()
def client(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    from kbrest.server import build_app

    return TestClient(build_app())


def test_rest_401_without_token(client):
    assert client.get("/api/stats").status_code == 401


def test_rest_401_wrong_token(client):
    r = client.get("/api/stats", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


def test_rest_search_returns_hits_with_code_ref_and_trust(client):
    ingest(
        "motor-ctl",
        "gotcha",
        "BMS3310 ADC channel",
        "The BMS3310 needs ADC settling time; the first sample is stale.",
        tags=["protocol:spi"],
        code_ref={"repo": "motor-ctl", "path": "src/bms3310.c", "lines": "52-97"},
    )
    r = client.get("/api/search", params={"q": "BMS3310 ADC"}, headers=AUTH)
    assert r.status_code == 200
    hits = r.json()
    assert hits and any(h["title"] == "BMS3310 ADC channel" for h in hits)
    top = next(h for h in hits if h["title"] == "BMS3310 ADC channel")
    assert top["trust"] == "verified"
    assert top["code_ref"]["path"] == "src/bms3310.c"


def test_rest_get_item_matches_kbcore(client):
    item_id = ingest("p", "note", "hello item", "a body about widgets")
    r = client.get(f"/api/items/{item_id}", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["item_id"] == item_id
    assert body["title"] == "hello item"
    assert "widgets" in body["body"]


def test_rest_post_item_then_search_finds_it(client):
    r = client.post(
        "/api/items",
        headers=AUTH,
        json={
            "project": "p",
            "type": "note",
            "title": "teal note",
            "body": "the sky-color is teal-42",
            "tags": ["protocol:i2c"],
            "code_ref": {"repo": "r", "path": "m.c"},
        },
    )
    assert r.status_code == 201
    item_id = r.json()["item_id"]
    assert isinstance(item_id, int)

    found = client.get("/api/search", params={"q": "teal-42 sky-color"}, headers=AUTH).json()
    assert any(h["item_id"] == item_id for h in found)


def test_rest_item_404_is_clean_not_500(client):
    r = client.get("/api/items/999999", headers=AUTH)
    assert r.status_code == 404
    assert "error" in r.json() and "traceback" not in r.text.lower()


def test_rest_bad_method_405(client):
    assert client.delete("/api/stats", headers=AUTH).status_code == 405


def test_rest_stats_shape(client):
    ingest("p", "note", "n", "body")
    s = client.get("/api/stats", headers=AUTH).json()
    assert s["items_total"] >= 1
    assert "by_type" in s and "embed_model" in s and "chunks" in s


def test_rest_supersede_and_link_and_review(client):
    old = ingest("p", "gotcha", "old gotcha", "was wrong")
    # supersede with a new body
    r = client.post(
        f"/api/items/{old}/supersede",
        headers=AUTH,
        json={"reason": "corrected", "new_body": "the corrected wisdom"},
    )
    assert r.status_code == 200
    new_id = r.json()["new_item_id"]
    assert isinstance(new_id, int)

    bug = ingest("p", "bug", "bug", "a bug body")
    fix = ingest("p", "note", "fix", "a fix body")
    lr = client.post(
        "/api/links",
        headers=AUTH,
        json={"src_item_id": fix, "rel": "fixes", "dst_item_id": bug},
    )
    assert lr.status_code == 201 and isinstance(lr.json()["relation_id"], int)

    # a bad relation → clean 400, not 500
    bad = client.post(
        "/api/links",
        headers=AUTH,
        json={"src_item_id": fix, "rel": "not-a-rel", "dst_item_id": bug},
    )
    assert bad.status_code == 400 and "error" in bad.json()


# --------------------------------------------------------------------------
# POST /api/enrol — a machine exchanges a one-time code for its own credential.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "address"), [("192.0.2.5", "192.0.2.5"), ("bad address", "testclient")]
)
def test_enrol_redeems_a_code_for_the_machines_own_credential(client, header, address):
    from kbcore import db, enrolment, scope

    with scope.use_principal(scope.OWNER):
        issued = enrolment.create_code(project="myproj")
    r = client.post(
        "/api/enrol",
        json={"machine": "laptop"},
        headers={"Authorization": f"Bearer {issued.code}", "CF-Connecting-IP": header},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # A SCOPED, revocable credential — never the master key.
    assert body["token"] != TEST_TOKEN
    assert body["is_owner"] is False
    assert body["project"] == "myproj"
    assert body["principal"] == "myproj@laptop"
    with db.connect() as conn:
        assert conn.execute(
            "SELECT redeemed_from, redeemed_note FROM enrolment_codes WHERE redeemed_at IS NOT NULL"
        ).fetchall() == [(address, "laptop")]


def test_the_enrol_answer_says_what_the_installer_has_to_pass_on(client):
    """Whose live token was replaced, and the project that a grantee's code was asked for:
    their token carries all their projects, so ``project`` is empty and the line in
    kb-tokens.env would have no name."""
    from kbcore import enrolment, principals, scope

    def redeem(issuer: scope.Principal) -> dict:
        with scope.use_principal(issuer):
            code = enrolment.create_code(project="My_Proj").code
        r = client.post(
            "/api/enrol", json={"machine": "pc"}, headers={"Authorization": f"Bearer {code}"}
        )
        assert r.status_code == 200, r.text
        return r.json()

    assert redeem(scope.OWNER)["warning"] is None
    again = redeem(scope.OWNER)
    assert "my-proj@pc" in again["warning"] and again["code_project"] == "my-proj"

    principals.create_principal("alice", kind="token", role="contributor")
    principals.grant("alice", "my-proj", rw=True)
    hers = redeem(principals.resolve_name("alice"))
    assert (hers["project"], hers["code_project"]) == (None, "my-proj")


def test_enrol_is_single_use_over_http(client):
    from kbcore import enrolment, scope

    with scope.use_principal(scope.OWNER):
        issued = enrolment.create_code(project="myproj")
    h = {"Authorization": f"Bearer {issued.code}"}
    assert client.post("/api/enrol", json={}, headers=h).status_code == 200
    second = client.post("/api/enrol", json={}, headers=h)
    assert second.status_code >= 400, "a redeemed code was accepted twice"


def test_a_real_bearer_cannot_use_the_enrol_route(client):
    """A credential that already works must not be able to mint a second one.

    The route is reachable only by the zero-authority enrolling identity; anyone
    else gets the same unknown-path 404 the rest of the surface uses, so the
    route's existence is not an oracle either.
    """
    r = client.post("/api/enrol", json={"machine": "x"}, headers=AUTH)
    assert r.status_code == 404


def test_enrol_rejects_an_unknown_code(client):
    from kbcore import enrolment

    r = client.post(
        "/api/enrol",
        json={},
        headers={"Authorization": f"Bearer {enrolment.mint_code()}"},
    )
    assert r.status_code >= 400
    assert TEST_TOKEN not in r.text


def test_enrol_route_is_not_reachable_without_any_credential(client):
    assert client.post("/api/enrol", json={}).status_code == 401


# --------------------------------------------------------------------------
# GET /api/setup/{name} — a new machine fetches the hooks instead of a model
# reproducing ~23k tokens of shell into the caller's context.
# --------------------------------------------------------------------------


def test_setup_scripts_are_served_verbatim(client):
    from pathlib import Path

    for name in ("install.sh", "flush-session-to-kb.sh", "kb-session-brief.sh", "kb-mcp-call.sh"):
        r = client.get(f"/api/setup/{name}", headers=AUTH)
        assert r.status_code == 200, name
        on_disk = (
            Path(__file__).resolve().parents[1] / "src" / "kbmcp" / "setup_assets" / name
        ).read_text()
        assert r.text == on_disk, f"{name} was altered in transit"


def test_an_enrolment_code_may_fetch_the_scripts_without_spending_itself(client):
    """A brand-new machine holds nothing but the code, so it must be able to
    download the installer — and doing so must NOT redeem the code, or the
    bootstrap would consume its own credential before using it."""
    from kbcore import enrolment, scope

    with scope.use_principal(scope.OWNER):
        issued = enrolment.create_code(project="myproj")
    h = {"Authorization": f"Bearer {issued.code}"}
    assert client.get("/api/setup/install.sh", headers=h).status_code == 200
    # Still redeemable afterwards.
    assert client.post("/api/enrol", json={}, headers=h).status_code == 200


def test_the_setup_route_is_not_a_file_read_primitive(client):
    for bad in (
        "../../../etc/passwd",
        "..%2f..%2fetc%2fpasswd",
        ".env",
        "SKILL.md",
        "server.py",
    ):
        r = client.get(f"/api/setup/{bad}", headers=AUTH)
        assert r.status_code in (404, 400), f"{bad!r} was served"
        assert "root:" not in r.text


def test_setup_scripts_need_a_credential(client):
    assert client.get("/api/setup/install.sh").status_code == 401


def test_a_chunked_session_shares_one_source_uri_end_to_end(client):
    """The coalescing guarantee, asserted through the PRODUCING path.

    The drain groups queue rows by meta->>'source_uri'. The unit tests seeded
    that key themselves, so they proved the grouping while asserting nothing
    about whether anything supplies it — and nothing did: a real 38 MB session
    produced 45 rows with source_uri NULL, i.e. 45 separate 14B extractions.
    """
    from kbcore import ingest_queue

    for i in range(3):
        r = client.post(
            "/api/ingest-session",
            json={
                "project": "coalesce-e2e",
                "transcript": f"chunk {i}\n",
                "session_uri": "session:abc",
            },
            headers=AUTH,
        )
        assert r.status_code == 202, r.text

    groups = ingest_queue.pending_groups(limit=100, quiet_minutes=0)
    mine = [g for g in groups if g["source_uri"] == "session:abc"]
    assert len(mine) == 1, f"the session did not coalesce: {[g['uri'] for g in groups]}"
    assert len(mine[0]["rows"]) == 3, "not every chunk joined the group"


def test_a_submission_without_a_session_uri_still_works(client):
    """Backward compatibility: an older hook sends no session_uri and must still
    be accepted, landing as its own group exactly as before."""
    r = client.post(
        "/api/ingest-session",
        json={"project": "coalesce-e2e", "transcript": "lone chunk\n"},
        headers=AUTH,
    )
    assert r.status_code == 202, r.text


def test_rest_search_floats_the_boosted_project_without_hiding_the_others(client):
    """The session hooks recall over REST on every remote box; without boost_project
    there, a grantee's recall had no local float while MCP had one (KB 41208)."""
    body = "The BMS3310 needs ADC settling time; the first sample is stale."
    ingest("motor-ctl", "gotcha", "BMS3310 ADC channel gotcha", body)
    ingest("other-proj", "gotcha", "BMS3310 ADC channel gotcha (copy)", body + " Seen again.")
    q = {"q": "ADC channel"}
    for boost in ("other-proj", "motor-ctl"):
        r = client.get("/api/search", params=q | {"boost_project": boost}, headers=AUTH)
        assert r.status_code == 200
        hits = r.json()
        assert hits[0]["project"] == boost, "the boost floats the caller's project"
        assert {h["project"] for h in hits} == {"motor-ctl", "other-proj"}, "and hides none"
