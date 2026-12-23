"""kbcore.hook_names — a machine's credential carries the names that the hooks really use.

A token for ``my_repo`` was made, found by the hooks under the right variable, and refused at
every upload, because they file the folder under ``my-repo``. And a name that the KB does not
accept was only noticed after the one-time code was spent.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kbcore import enrolment, hook_names, ingest_queue, principals, project_tokens, scope
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest

HOOK = (
    Path(__file__).resolve().parents[1] / "contrib/claude/kb-session-flush/flush-session-to-kb.sh"
)
NAMES = [
    "my_repo", "My App", "site.web", "kb hook rig", "already-right", "UPPER", "x1", "7",
    "--a--b--", "a__b..c", " spaces ", "two\nlines", "o'brien", "$(id)", "a/b", "../escape",
    "ÜNIT-Ö", "données", "日本", "K", "_", "", "x" * 70,
]  # fmt: skip


# Alike in their first 41 characters, which is all that a machine's name can have.
CLOUD_HOSTS = [f"acme-runner-eu-central-1-production-pool-{n}" for n in (107, 108)]


@pytest.fixture()
def as_owner():
    with scope.use_principal(scope.OWNER):
        yield


# ------------------------------------------------------------------ the rule


@pytest.mark.parametrize("locale", ["C", "C.UTF-8"])
def test_the_rule_is_the_hooks_own(locale: str):
    """Two implementations of one rule: the shipped function runs beside kbcore's."""
    shipped = [ln for ln in HOOK.read_text().splitlines() if ln.startswith("kb_slugify() {")]
    assert len(shipped) == 1, "the hook's naming rule moved — this test must follow it"
    script = shipped[0] + '\nfor n in "$@"; do kb_slugify "$n"; printf "\\0"; done'
    out = subprocess.run(
        ["bash", "-c", script, "-", *NAMES],
        env={"PATH": os.environ["PATH"], "LC_ALL": locale},
        capture_output=True,
        check=True,
    ).stdout.decode()
    assert dict(zip(NAMES, out.split("\0"), strict=False)) == {
        n: hook_names.slugify(n) for n in NAMES
    }


def test_a_long_machine_name_keeps_its_end_as_a_hash():
    """Cloud hosts differ only at the end. Cut off, the second one's token revoked the first's."""
    short = [hook_names.machine_name(h) for h in CLOUD_HOSTS]
    assert len(set(short)) == 2 and all(len(s) <= hook_names.MAX_MACHINE for s in short), short
    assert all(s.startswith("acme-runner-eu-central-1-") for s in short), "nobody would know it"
    assert short == [hook_names.machine_name(h) for h in CLOUD_HOSTS], "one host, one name"
    assert hook_names.machine_name("x" * 41) == "x" * 41, "a name that fits stays as it is"


# --------------------------------------------------------- before a code is made


def _codes() -> int:
    with connect() as conn:
        return conn.execute("SELECT count(*) FROM enrolment_codes").fetchone()[0]


def test_a_code_is_made_for_the_hooks_name(kb, as_owner):
    issued = enrolment.create_code(project="My_App.v2")
    assert issued.project == "my-app-v2"
    cred = enrolment.redeem(issued.code, machine="laptop")
    assert (cred.project, cred.principal_name) == ("my-app-v2", "my-app-v2@laptop")
    assert principals.resolve_token(cred.token).write_projects == frozenset({"my-app-v2"})


@pytest.mark.parametrize("name", ["...", "日本", "x" * 64])
def test_a_project_that_has_no_such_name_gets_no_code(kb, as_owner, name: str):
    with pytest.raises(InvalidOperation, match=r"\.kbproject"):
        enrolment.create_code(project=name)
    assert _codes() == 0


def test_a_token_for_another_spelling_is_refused_and_the_right_one_named(kb, as_owner):
    """Also when the KB has a project of that very name, from a scan of the repository or an
    earlier save: no hook could use the token."""
    ingest("my_repo", "note", "seed", "seed body")
    with pytest.raises(InvalidOperation, match="project='my-repo'"):
        project_tokens.issue("my_repo", machine="laptop")
    assert project_tokens.issue("my-repo", machine="laptop").project == "my-repo"


def test_a_person_gets_no_code_for_a_project_they_cannot_write(kb, as_owner):
    """Their code became a token with the access they had. For a project outside of it the
    guide and the installer reported success, and then the KB refused every session."""
    ingest("my_repo", "note", "seed", "seed body")
    principals.create_principal("alice", kind="token", role="contributor")
    principals.grant("alice", "my_repo", rw=True)  # another project than the hooks' my-repo
    principals.grant("alice", "read-only", rw=False)
    alice, said = principals.resolve_name("alice"), set()
    with scope.use_principal(alice):
        for asked, slug in (("my_repo", "my-repo"), ("read-only",) * 2, ("not-there",) * 2):
            with pytest.raises(InvalidOperation, match=f"'{slug}'") as code:
                enrolment.create_code(project=asked)
            with pytest.raises(InvalidOperation, match=f"'{slug}'") as token:
                project_tokens.issue(slug, machine="laptop")
            said |= {str(e.value).replace(slug, "X") for e in (code, token)}
    assert len(said) == 1, f"it tells which projects the KB has: {said}"
    assert _codes() == 0

    principals.grant("alice", "my-repo", rw=True)
    with scope.use_principal(alice):  # as the KB may still have her in its memory
        issued = enrolment.create_code(project="my_repo")
    hers = principals.resolve_token(enrolment.redeem(issued.code, machine="laptop").token)
    assert "my-repo" in hers.write_projects


def test_a_token_from_before_the_rule_can_still_be_revoked(kb, as_owner):
    principals.create_principal("my_repo@laptop", kind="token", role="contributor")
    assert project_tokens.revoke("my_repo", "laptop") is True


# ------------------------------------------------------- before a code is used up


def test_a_name_that_is_refused_costs_no_code(kb, as_owner):
    """Each of these spent the code first. The next one failed the same way."""
    code = enrolment.create_code(project="acme").code
    project_tokens.issue("acme", machine="old-pc")
    project_tokens.revoke("acme", "old-pc")
    for machine, reason in (("my pc", "KB_MACHINE"), ("old-pc", "revoked"), ("owner", "owner")):
        with pytest.raises(InvalidOperation, match=reason):
            enrolment.redeem(code, machine=machine)
        assert enrolment.is_live_code(code), f"the name {machine!r} used the code up"

    with transaction() as conn:  # a code from a KB that did not check the project yet
        conn.execute("UPDATE enrolment_codes SET project = 'my app'")
    with pytest.raises(InvalidOperation, match="'my-app'"):
        enrolment.redeem(code, machine="pc")
    with transaction() as conn:
        conn.execute("UPDATE enrolment_codes SET project = NULL")
    with pytest.raises(InvalidOperation, match="names no project"):
        enrolment.redeem(code, machine="pc")
    with transaction() as conn:
        conn.execute("UPDATE enrolment_codes SET project = 'acme'")

    assert enrolment.redeem(code, machine="pc").principal_name == "acme@pc"
    assert not enrolment.is_live_code(code)
    with pytest.raises(InvalidOperation, match="not valid"):
        enrolment.redeem(code, machine="pc-2")


def test_two_cloud_hosts_do_not_take_each_others_token(kb, as_owner):
    hosts = CLOUD_HOSTS
    creds = [enrolment.redeem(enrolment.create_code(project="acme").code, machine=h) for h in hosts]
    assert all(principals.resolve_token(c.token) for c in creds), "one shut the other out"
    renewed = project_tokens.issue("acme", machine=hosts[0])
    assert renewed.name == creds[0].principal_name, "one host has two names"
    assert renewed.replaced

    principals.create_principal("alice", kind="token", role="contributor")
    principals.grant("alice", "acme", rw=True)
    with scope.use_principal(principals.resolve_name("alice")):
        codes = [enrolment.create_code(project="acme").code for _ in hosts]
    names = [
        enrolment.redeem(c, machine=h).principal_name for c, h in zip(codes, hosts, strict=True)
    ]
    assert len(set(names)) == 2 and not any(n.endswith("-2") for n in names), names


# ------------------------------------------------- the token of another machine


def test_the_owner_hears_that_a_live_token_was_replaced(kb, as_owner):
    """Git Bash and WSL on one PC, or two cloned VMs, send one host name. The second to enrol
    took the first one's token, mailbox and channels, and nothing said so."""
    first = enrolment.redeem(enrolment.create_code(project="acme").code, machine="pc")
    assert first.warning is None and first.code_project == "acme"
    with scope.use_principal(principals.resolve_token(first.token)):
        ingest_queue.enqueue("acme", "a session", source_uri="session:one")

    second = enrolment.redeem(enrolment.create_code(project="acme").code, machine="pc")
    assert "acme@pc" in second.warning and "KB_MACHINE" in second.warning
    assert f"last used {datetime.now(UTC):%Y-%m-%d}" in second.warning
    assert second.token not in second.warning and principals.resolve_token(first.token) is None

    unused = project_tokens.issue("acme", machine="pc-2")
    assert unused.warning is None
    assert "never seen in use" in project_tokens.issue("acme", machine="pc-2").warning
    with transaction() as conn:  # one that has ended shuts no machine out
        conn.execute("UPDATE principals SET expires_at = now() WHERE name = 'acme@pc-2'")
    after_the_end = project_tokens.issue("acme", machine="pc-2")
    assert after_the_end.replaced and after_the_end.warning is None
    with scope.use_principal(principals.resolve_token(second.token)):
        renewed = project_tokens.issue("acme", machine="pc")
    assert renewed.replaced and renewed.warning is None, "a machine renewing its own token"
