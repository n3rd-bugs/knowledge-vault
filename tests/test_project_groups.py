"""Project group parsing, grant reconciliation and owner CLI."""

import subprocess
from io import StringIO
from pathlib import Path

import pytest
from dotenv import dotenv_values
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import group_leftovers, principals, project_groups, project_tokens, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "kb_project_groups", "acme=acme-api,acme-web,acme-docs")
    with scope.use_principal(scope.OWNER):
        yield


def grants(name):
    with connect() as conn:
        return set(
            conn.execute(
                "SELECT g.project, g.rw FROM principal_grants g "
                "JOIN principals p ON p.id = g.principal_id WHERE p.name = %s",
                (name,),
            ).fetchall()
        )


def test_parse():
    assert project_groups.parse(" ; acme = acme-api, acme-web ; globex=globex,globex-fw ;") == {
        "acme": frozenset({"acme-api", "acme-web"}),
        "globex": frozenset({"globex", "globex-fw"}),
    }
    assert project_groups.parse(" ; ") == {}
    for raw in ("a=x,y;b=y,z", "a=x,BAD", "a=x", "a=x,y;a=z,w", "bad/name=x,y"):
        with pytest.raises(InvalidOperation, match="segment") as error:
            project_groups.parse(raw)
        assert raw not in str(error.value)


def test_sync_and_unsync(kb, configured):
    principals.create_principal("acme-api@box")
    principals.grant("acme-api@box", "acme-api", rw=True)
    principals.grant("acme-api@box", "acme-web", rw=True)
    with transaction() as conn:
        conn.execute(
            "INSERT INTO mail_boxes (address, project, machine) VALUES (%s, %s, %s)",
            ("acme-api/box", "acme-api", "box"),
        )
    before = grants("acme-api@box")
    plan = project_groups.sync("acme")
    assert [(r.principal, r.project) for r in plan.rows] == [("acme-api@box", "acme-docs")]
    assert grants("acme-api@box") == before
    assert project_groups.status("acme").drift == plan.rows
    project_groups.sync("acme", apply=True)
    assert grants("acme-api@box") == before | {("acme-docs", False)}
    assert not project_groups.sync("acme").rows
    assert project_groups.unsync("acme").rows
    project_groups.unsync("acme", apply=True)
    assert grants("acme-api@box") == before


def test_the_template_and_its_example_survive_the_backup_scripts():
    """backup.sh, offsite.sh, archive.sh and ac_restore.sh source .env under ``set -euo pipefail``.
    Without quotes the `;` ended the assignment, and a second group whose name has a hyphen
    stopped every backup before the database was copied."""
    template = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    (example,) = [ln[2:] for ln in template.splitlines() if ln.startswith("# KB_PROJECT_GROUPS=")]
    text = f"{template}\n{example}\n"
    script = 'set -a; . /dev/stdin; set +a; printf %s "$KB_PROJECT_GROUPS"'
    ran = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script], input=text, capture_output=True, text=True
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == dotenv_values(stream=StringIO(text))["KB_PROJECT_GROUPS"]
    groups = project_groups.parse(ran.stdout)
    assert len(groups) == 2 and any("-" in name for name in groups)


def _machine(name: str) -> None:
    principals.create_principal(name)
    principals.grant(name, name.split("@", 1)[0], rw=True)


def test_reads_of_a_project_that_left_are_shown_and_removable(kb, configured, monkeypatch):
    """Two clients must not go on reading each other because of a wrong name in the first list."""
    tokens = ("acme-api@box", "acme-web@box", "acme-docs@box")
    for name in tokens:
        _machine(name)
    project_groups.sync("acme", apply=True, include_dormant=True)
    assert not project_groups.status("acme").leftovers and not group_leftovers.prune().rows

    monkeypatch.setattr(settings, "kb_project_groups", "acme=acme-api,acme-web")
    wrong = {
        ("acme-api@box", "acme-docs"),
        ("acme-docs@box", "acme-api"),
        ("acme-docs@box", "acme-web"),
        ("acme-web@box", "acme-docs"),
    }
    status = project_groups.status("acme")
    assert {(r.principal, r.project) for r in status.leftovers} == wrong
    assert not status.drift
    assert {(r.principal, r.project) for r in group_leftovers.prune().rows} == wrong
    left = {("acme-docs", True), ("acme-api", False), ("acme-web", False)}
    assert grants("acme-docs@box") == left, "a dry run must change nothing"

    runner = CliRunner()
    shown = runner.invoke(app, ["project", "group", "show", "acme"]).output
    assert "left over, not in this list: acme-docs@box -> acme-api" in shown
    assert "prune acme-api@box acme-docs@box acme-web@box --apply" in shown
    refused = runner.invoke(app, ["project", "group", "prune", "--apply"])
    assert refused.exit_code == 1 and "--all" in refused.output
    one = runner.invoke(app, ["project", "group", "prune", "acme-docs@box", "--apply"])
    assert one.exit_code == 0 and "2 read grant(s) removed" in one.output
    assert grants("acme-docs@box") == {("acme-docs", True)}
    assert grants("acme-api@box") == {
        ("acme-api", True),
        ("acme-docs", False),
        ("acme-web", False),
    }
    rest = runner.invoke(app, ["project", "group", "prune", "--all", "--apply"])
    assert rest.exit_code == 0 and "2 read grant(s) removed" in rest.output
    for name, other in (("acme-api@box", "acme-web"), ("acme-web@box", "acme-api")):
        assert grants(name) == {(name.split("@")[0], True), (other, False)}


def test_a_group_that_is_gone_and_a_read_given_by_hand_are_listed(kb, configured, monkeypatch):
    _machine("acme-api@box")
    project_groups.sync("acme", apply=True, include_dormant=True)
    _machine("globex@pc")
    principals.grant("globex@pc", "acme-web")  # by hand, no group has it
    for person in ("reader", "alice@example.com"):  # never a leftover
        principals.create_principal(person)
        principals.grant(person, "acme-web")
    monkeypatch.setattr(settings, "kb_project_groups", "")
    assert [(r.principal, r.project) for r in group_leftovers.prune().rows] == [
        ("acme-api@box", "acme-docs"),
        ("acme-api@box", "acme-web"),
        ("globex@pc", "acme-web"),
    ]
    group_leftovers.prune(frozenset({"acme-api@box"}), apply=True)
    assert grants("globex@pc") == {("globex", True), ("acme-web", False)}
    assert grants("reader") == {("acme-web", False)}
    with scope.use_principal(principals.resolve_name("reader")):
        with pytest.raises(InvalidOperation):
            group_leftovers.prune(apply=True)


def test_a_write_grant_that_leads_out_of_the_group_is_shown_and_never_removed(
    kb, configured, monkeypatch
):
    """After a wrong list, a write grant given by hand keeps two clients readable to each other."""
    _machine("acme-api@box")
    principals.grant("acme-api@box", "globex", rw=True)
    _machine("globex@pc")
    principals.grant("globex@pc", "acme-web", rw=True)
    before = grants("acme-api@box") | grants("globex@pc")
    status = project_groups.status("acme")
    assert not status.leftovers
    assert {(r.principal, r.project) for r in status.foreign_writes} == {
        ("acme-api@box", "globex"),
        ("globex@pc", "acme-web"),
    }
    shown = CliRunner().invoke(app, ["project", "group", "show", "acme"]).output
    assert "may also WRITE outside this list, given by hand: globex@pc -> acme-web" in shown
    assert not group_leftovers.prune(apply=True).rows
    assert grants("acme-api@box") | grants("globex@pc") == before
    monkeypatch.setattr(settings, "kb_project_groups", "acme=acme-api,acme-web,globex")
    assert not project_groups.status("acme").foreign_writes


def test_dead_tokens_skipped(kb, configured):
    for machine in ("dead", "expired"):
        principals.create_principal(f"acme-api@{machine}")
        principals.grant(f"acme-api@{machine}", "acme-api", rw=True)
    principals.revoke("acme-api@dead")
    with transaction() as conn:
        conn.execute(
            "UPDATE principals SET expires_at = now() - interval '1 day' WHERE name = %s",
            ("acme-api@expired",),
        )
    assert not project_groups.sync("acme", apply=True).rows
    assert not project_groups.status("acme").tokens


def test_issuance_and_listing(kb, configured):
    issued = project_tokens.issue("acme-api", machine="box")
    resolved = principals.resolve_token(issued.token)
    assert resolved.read_projects == frozenset({"acme-api", "acme-web", "acme-docs"})
    assert resolved.write_projects == frozenset({"acme-api"})
    assert any(row["name"] == issued.name for row in project_tokens.list_for("acme-api"))
    assert not any(row["name"] == issued.name for row in project_tokens.list_for("acme-web"))
    principals.create_principal("grantee")
    principals.grant("grantee", "acme-api", rw=True)
    principals.grant("grantee", "acme-web")
    with scope.use_principal(principals.resolve_name("grantee")):
        other = project_tokens.issue("acme-api", machine="other")
    resolved = principals.resolve_token(other.token)
    assert resolved.read_projects == frozenset({"acme-api", "acme-web"})
    assert resolved.write_projects == frozenset({"acme-api"})


def test_unknown_and_owner_guard(kb, configured):
    for function in (project_groups.status, project_groups.sync, project_groups.unsync):
        with pytest.raises(NotFound) as error:
            function("secret-unknown")
        assert str(error.value) == project_groups.UNKNOWN_GROUP
    principals.create_principal("grantee")
    with scope.use_principal(principals.resolve_name("grantee")):
        for function in (project_groups.sync, project_groups.unsync):
            with pytest.raises(InvalidOperation):
                function("acme", apply=True)


def test_cli(kb, configured):
    runner = CliRunner()
    for args, expected in (
        (["list"], "acme-api"),
        (["show", "acme"], "active items"),
        (["sync", "acme"], "--apply"),
    ):
        result = runner.invoke(app, ["project", "group", *args])
        assert result.exit_code == 0, result.output
        assert expected in result.output
    result = runner.invoke(app, ["project", "group", "show", "secret-unknown"])
    assert result.exit_code == 1
    assert result.output.strip() == "error: " + project_groups.UNKNOWN_GROUP


def test_a_malformed_map_never_stops_a_machine_being_set_up(kb, monkeypatch, caplog):
    """A typo in KB_PROJECT_GROUPS is logged; the token is issued without sibling reads."""
    monkeypatch.setattr(settings, "kb_project_groups", "acme=acme-api")
    with scope.use_principal(scope.OWNER):
        issued = project_tokens.issue("acme-api", machine="box")
        result = CliRunner().invoke(app, ["project", "group", "list"])
    assert principals.resolve_token(issued.token).read_projects == frozenset({"acme-api"})
    assert "malformed" in caplog.text
    assert result.exit_code == 1
    assert "segment 1" in result.output and "acme" not in result.output


def test_an_extra_rw_grant_on_a_member_does_not_make_a_member(kb, configured):
    """Codex review 2026-12-22: the home is the project in the token's own name."""
    principals.create_principal("alpha@box")
    principals.grant("alpha@box", "alpha", rw=True)
    principals.grant("alpha@box", "acme-web", rw=True)
    assert not project_groups.sync("acme", apply=True).rows
    assert "alpha@box" not in project_groups.status("acme").tokens
    assert not any(row["name"] == "alpha@box" for row in project_tokens.list_for("acme-web"))
    assert any(row["name"] == "alpha@box" for row in project_tokens.list_for("alpha"))


def test_a_failed_sibling_grant_still_hands_out_the_token(kb, configured, monkeypatch, caplog):
    """Codex review 2026-12-22: the token is live before the sibling reads are written,
    so a failure there must not swallow its plaintext."""

    def broken():
        raise RuntimeError("database went away")

    monkeypatch.setattr(project_groups, "transaction", broken)
    issued = project_tokens.issue("acme-api", machine="box")
    assert issued.token
    assert principals.resolve_token(issued.token).read_projects == frozenset({"acme-api"})
    assert "issued without them" in caplog.text


def test_dormant_sync_override_and_show(kb, configured):
    for machine in ("active", "old", "never"):
        name = f"acme-api@{machine}"
        principals.create_principal(name)
        principals.grant(name, "acme-api", rw=True)
    with transaction() as conn:
        for machine, age in (("active", 1), ("old", 90)):
            conn.execute(
                "INSERT INTO mail_boxes (address, project, machine, last_seen_at) "
                "VALUES (%s, %s, %s, now() - make_interval(days => %s))",
                (f"acme-api/{machine}", "acme-api", machine, age),
            )
    plan = project_groups.sync("acme")
    assert {row.principal for row in plan.rows} == {"acme-api@active"}
    assert all(row.last_seen is not None for row in plan.rows)
    status = project_groups.status("acme")
    assert {row.name for row in status.dormant} == {"acme-api@old", "acme-api@never"}
    assert {row.principal for row in status.drift} == {"acme-api@active"}
    runner = CliRunner()
    shown = runner.invoke(app, ["project", "group", "show", "acme"])
    assert shown.exit_code == 0, shown.output
    assert "dormant, skipped" in shown.output and "never used" in shown.output
    assert "missing: acme-api@old" not in shown.output
    dry = runner.invoke(app, ["project", "group", "sync", "acme", "--include-dormant"])
    assert dry.exit_code == 0, dry.output
    planned = [line for line in dry.output.splitlines() if " -> " in line]
    assert len(planned) == 6 and all("last seen:" in line for line in planned)
    assert "never used" in dry.output
    project_groups.sync("acme", apply=True, include_dormant=True)
    assert ("acme-web", False) in grants("acme-api@never")
    project_groups.unsync("acme", apply=True)
    assert ("acme-web", False) not in grants("acme-api@never")
