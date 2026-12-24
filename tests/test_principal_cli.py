"""kb principal CLI — create/grant/revoke/rotate/list round-trips (owner-local).

Uses typer's CliRunner against the real kb_test DB (Ollama mocked by conftest).
Asserts the secret is printed exactly ONCE at create/rotate and NEVER by list.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import principals, project_tokens
from kbcore.config import settings

pytestmark = pytest.mark.usefixtures("kb")

runner = CliRunner()


def _run(*args: str):
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def test_create_grant_list_roundtrip():
    out = _run("principal", "create", "alice")
    assert "created token principal" in out
    # the printed token authenticates and is a kbg_ secret
    token_line = [ln for ln in out.splitlines() if ln.startswith("kbg_")]
    assert token_line, out
    token = token_line[0].strip()
    _run("principal", "grant", "alice", "proj-a", "--rw")
    _run("principal", "grant", "alice", "proj-b")
    p = principals.resolve_token(token)
    assert p is not None
    assert p.read_projects == frozenset({"proj-a", "proj-b"})
    assert p.write_projects == frozenset({"proj-a"})
    listed = _run("principal", "list")
    assert "alice" in listed
    assert "proj-a(rw)" in listed and "proj-b" in listed
    assert token not in listed, "list must never print a secret"


def test_revoke_then_token_dead(monkeypatch):
    from kbcore.config import settings

    monkeypatch.setattr(settings, "kb_principal_cache_ttl", 0)
    out = _run("principal", "create", "bob")
    token = next(ln.strip() for ln in out.splitlines() if ln.startswith("kbg_"))
    assert principals.resolve_token(token) is not None
    _run("principal", "revoke", "bob")
    assert principals.resolve_token(token) is None


def test_rotate_prints_new_secret(monkeypatch):
    from kbcore.config import settings

    monkeypatch.setattr(settings, "kb_principal_cache_ttl", 0)
    out = _run("principal", "create", "carol")
    old = next(ln.strip() for ln in out.splitlines() if ln.startswith("kbg_"))
    rot = _run("principal", "rotate", "carol")
    new = next(ln.strip() for ln in rot.splitlines() if ln.startswith("kbg_"))
    assert new != old
    assert principals.resolve_token(old) is None
    assert principals.resolve_token(new) is not None


def test_create_google_principal_has_no_token():
    out = _run("principal", "create", "web-user", "--email", "user@example.com")
    assert "created google principal" in out
    assert not any(ln.startswith("kbg_") for ln in out.splitlines())
    _run("principal", "grant", "web-user", "proj-x")
    assert principals.resolve_email("user@example.com") is not None


def _reads(name: str) -> dict[str, bool]:
    (info,) = [p for p in principals.list_principals() if p.name == name]
    return dict(info.grants)


def _token(output: str) -> principals.Principal:
    """The token is the last line, so that a script can take it."""
    who = principals.resolve_token(output.splitlines()[-1])
    assert who is not None, output
    return who


def test_restore_names_the_reads_that_no_group_explains_any_more(monkeypatch):
    """`kb project group prune` looks at live tokens only, so it had said nothing about them."""
    monkeypatch.setattr(settings, "kb_project_groups", "acme=acme-api,acme-web")
    project_tokens.issue("acme-api", machine="laptop")
    project_tokens.issue("acme-api", machine="desktop")  # has a read left over as well
    principals.grant("acme-api@desktop", "acme-old")
    _run("principal", "revoke", "acme-api@laptop")
    unchanged = _run("principal", "restore", "acme-api@laptop")
    assert "prune" not in unchanged, "its group explains what it reads"

    _run("principal", "revoke", "acme-api@laptop")
    monkeypatch.setattr(
        settings, "kb_project_groups", "acme=acme-api,acme-fw;globex=globex,acme-web"
    )
    assert "acme-api@laptop" not in _run("project", "group", "prune")
    out = _run("principal", "restore", "acme-api@laptop")
    assert _token(out).read_projects == {"acme-api", "acme-web"}, "nothing goes unasked"
    assert "acme-web" in next(line for line in out.splitlines() if "no group" in line)
    (command,) = [line.split("kb ", 1)[1] for line in out.splitlines() if "--apply" in line]
    _run(*command.split())
    assert _reads("acme-api@laptop") == {"acme-api": True}


def test_restore_shows_the_new_token_also_when_the_groups_cannot_be_read(monkeypatch):
    project_tokens.issue("acme-api", machine="laptop")
    principals.grant("acme-api@laptop", "acme-web")
    _run("principal", "revoke", "acme-api@laptop")
    monkeypatch.setattr(settings, "kb_project_groups", "acme=")
    out = _run("principal", "restore", "acme-api@laptop")
    assert "invalid project group at segment 1" in out
    assert _token(out).write_projects == {"acme-api"}


def _guest(ends: datetime) -> None:
    principals.create_principal("bob", kind="google", email="bob@example.com", expires_at=ends)
    principals.grant("bob", "acme-api")
    _run("principal", "revoke", "bob")


def test_restore_says_that_an_end_date_has_passed_and_can_set_a_new_one():
    """The access came back without an end, and nothing said so."""
    now = datetime.now(UTC)
    _guest(now - timedelta(days=2))
    out = _run("principal", "restore", "bob")
    assert f"{now - timedelta(days=2):%Y-%m-%d}" in out and "no end now" in out

    _run("principal", "revoke", "bob")
    assert "no end now" not in _run("principal", "restore", "bob"), "there was none to lose"

    _run("principal", "revoke", "bob")
    gone = runner.invoke(app, ["principal", "restore", "bob", "--expires", "2020-01-01"])
    assert gone.exit_code == 1 and principals.resolve_email("bob@example.com") is None
    week = (now + timedelta(days=7)).date().isoformat()
    assert f"ends on {week}" in _run("principal", "restore", "bob", "--expires", week)
    assert f"expires {week}" in _run("principal", "list")
    assert principals.resolve_email("bob@example.com") is not None


def test_restore_keeps_an_end_date_that_is_still_to_come():
    later = datetime.now(UTC) + timedelta(days=30)
    _guest(later)
    assert f"ends on {later:%Y-%m-%d}" in _run("principal", "restore", "bob")

    sooner = f"{datetime.now(UTC) + timedelta(days=3):%Y-%m-%d}"
    again = runner.invoke(app, ["principal", "restore", "bob", "--expires", sooner])
    assert again.exit_code == 1 and "revoke it first" in again.output
    _run("principal", "revoke", "bob")
    assert f"ends on {sooner}" in _run("principal", "restore", "bob", "--expires", sooner)
    assert f"expires {sooner}" in _run("principal", "list")


def test_restore_warns_of_a_persons_sign_ins_from_before():
    """A token gets a new secret, so what was signed in with the old one stays out. An e-mail
    address stays the same, for the web page and for the connector in Claude."""
    from kbmcp.principal_ctx import resolve_google_email
    from kbweb.auth import MAX_AGE

    _guest(datetime.now(UTC) + timedelta(days=30))
    mark = principals.sign_in_mark("bob@example.com")
    out = _run("principal", "restore", "bob")
    assert principals.resolve_name("bob", mark) is not None
    assert f"until {MAX_AGE // 3600} hours after" in out
    assert resolve_google_email("bob@example.com").read_projects == {"acme-api"}
    assert "connector in Claude" in out

    _run("principal", "create", "ci")
    _run("principal", "revoke", "ci")
    assert "hours" not in _run("principal", "restore", "ci")
