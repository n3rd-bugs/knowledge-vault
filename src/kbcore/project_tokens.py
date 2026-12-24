"""kbcore.project_tokens — one revocable credential per (project, machine).

The problem this replaces: a machine capturing sessions held ONE credential for
everything. For the owner that was ``KB_TOKEN`` itself, which cannot be revoked
without rotating every machine, and which grants far more than "write my
sessions into this project".

A project token is the narrow version:

* **Scoped.** A ``kbg_`` principal with the ``contributor`` role and exactly one
  read-write grant — the named project. It can search, browse and save there,
  and it can do nothing anywhere else, unless the owner puts the project in a
  group (:mod:`kbcore.project_groups`).
* **Per machine.** Named ``<project>@<machine>``, so revoking one laptop does
  not disturb the same project on another, and the audit log names which
  machine wrote what. Both parts follow :mod:`kbcore.hook_names`: a token for a
  spelling that the hooks do not use would never be used.
* **Revocable.** ``kb principal revoke <name>`` (a timestamp flip, never a
  delete) stops it at the next request. Nothing else has to change.
* **Self-service, within the caller's own authority.** The requester's scope
  decides: an owner may take a token for any project including one that does
  not exist yet; a grantee only for projects they can already write; an
  identity with no write access gets nothing. A token is therefore never a way
  to gain access, only a way to carry access you already have to a machine.
* **Proof of its machine.** Session mail shows ``<project>@<machine>`` as the
  verified sender (kbcore.mail), so a machine's token may renew itself and
  nothing else (:func:`refuse_machine_token`), and only the owner replaces a
  token that is live.

Expiry is opt-in. A hook credential that expires without warning is a silent
capture outage, so the default is no expiry — the answer to a compromised
machine is revocation, which is immediate and specific.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from kbcore import hook_names, principal_activity, principals, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation

log = logging.getLogger("kbcore.project_tokens")

# The role a capture credential needs and no more: search + browse + save.
# Deliberately NOT reviewer (no review-resolve) and never owner.
TOKEN_ROLE = "contributor"

# Any project name the KB may hold, which is more than the hooks' spelling allows.
_SLUG_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,62}\Z")


@dataclass(frozen=True)
class ProjectToken:
    """A freshly issued credential. ``token`` is plaintext and shown once."""

    name: str
    project: str
    machine: str
    token: str
    expires_at: datetime | None
    replaced: bool  # True when an older token for the same (project, machine) was revoked
    warning: str | None = None  # the owner replaced one that another machine may be using


def principal_name(project: str, machine: str) -> str:
    return f"{project}@{machine}"


def refuse_machine_token(me: scope.Principal) -> None:
    """A machine's own token proves that machine, so it must never lead to a credential
    with another name: not here, and not by way of an enrolment code."""
    if principals.is_machine(me):
        raise InvalidOperation(
            f"{me.name} is a machine's own project token. It can renew itself, but only the "
            "KB owner can set up another machine."
        )


def refuse_owners_machine(machine: str) -> None:
    """What is answered at a machine in ``KB_ANSWER_MACHINES`` counts as the owner's own words
    (kbworker.answers), so nobody else takes its name, on purpose or by chance."""
    if machine.lower() in settings.answer_machines:
        raise InvalidOperation(
            f"{machine} is the name of a machine at which only the KB owner works, so nobody else "
            "can set it up. KB_MACHINE on this machine gives it another name"
        )


def refuse_unwritable(me: scope.Principal, project: str | None) -> None:
    """A credential for a project that its person cannot write looks like a success, and then
    the KB refuses every session. So it is refused before a token or a code is made."""
    if project and project not in me.write_projects:
        raise InvalidOperation(
            f"you have no write access to {project!r}, which is how the hooks spell this project, "
            "so the KB would refuse every session. Ask its owner for write access to that name"
        )


def issue(
    project: str,
    *,
    machine: str = "default",
    expires_days: int | None = None,
    note: str | None = None,
) -> ProjectToken:
    """Issue (or re-issue) the token for ``project`` on ``machine``.

    Authority comes from :mod:`kbcore.scope`, never from an argument. The caller
    must be able to WRITE the project — so this can carry existing access to a
    machine but can never create access. An owner may name a project that does
    not exist yet: that is the "starting a new project" case, and projects
    auto-upsert on first write anyway.

    Re-issuing REVOKES the previous token for the same (project, machine) in the
    same transaction, so a machine only ever has one live credential per project
    and a leaked one stops working the moment it is replaced.

    Returns the plaintext secret exactly once — only its hash is stored (the
    marker sentence: :data:`kbcore.scrub.MINTED_SECRETS` must list this
    function).
    """
    proj, mach = hook_names.require_slug(project), hook_names.machine_name(machine)
    me = scope.current()

    if not me.is_owner:
        # A grantee may only carry access it already holds. Owners skip this:
        # assert_writable would reject a project that does not exist yet, which
        # is precisely the case they are allowed to open.
        refuse_unwritable(me, proj)
        if me.name != principal_name(proj, mach):
            refuse_machine_token(me)
            refuse_owners_machine(mach)

    name = principal_name(proj, mach)
    expires_at = datetime.now(UTC) + timedelta(days=int(expires_days)) if expires_days else None

    replaced, warning = False, None
    with transaction() as conn:
        row = conn.execute(
            "SELECT id, revoked_at FROM principals WHERE name = %s", (name,)
        ).fetchone()
        if row is not None and row[1] is not None:
            raise InvalidOperation(
                f"{name} was revoked, and a revoked name is not used again. KB_MACHINE on that "
                "machine gives it another name, or the owner lets this one in again on the "
                f"server: kb principal restore {name}"
            )
        if row is not None and not me.is_owner and me.name != name:
            raise InvalidOperation(f"{name} already exists; only the KB owner can replace it")
        if row is not None and me.is_owner:
            warning = _replaced_warning(name, principal_activity.last_seen(conn))
        if row is not None:
            # Rotate rather than accumulate: the old secret stops working now.
            conn.execute("UPDATE principals SET revoked_at = now() WHERE id = %s", (row[0],))
            replaced = True
        if replaced:
            # The name is UNIQUE, so a revoked row must step aside before the
            # replacement can take it. Keep the history under a dated alias
            # rather than deleting it (Invariant 5).
            conn.execute(
                "UPDATE principals SET name = %s WHERE id = %s",
                (f"{name}#revoked-{datetime.now(UTC):%Y%m%d%H%M%S%f}", row[0]),
            )

    _, token = principals.create_principal(
        name,
        kind="token",
        role=TOKEN_ROLE,
        expires_at=expires_at,
        note=note or f"project token for {proj} on {mach} (issued to {me.name})",
    )
    principals.grant(name, proj, rw=True)
    from kbcore import project_groups

    project_groups.grant_sibling_reads(name, proj, None if me.is_owner else me.read_projects)
    principals._clear_cache()

    log.info("project token issued: %s (replaced=%s, expires=%s)", name, replaced, expires_at)
    return ProjectToken(
        name=name,
        project=proj,
        machine=mach,
        token=str(token),
        expires_at=expires_at,
        replaced=replaced,
        warning=warning,
    )


def _replaced_warning(name: str, seen: dict[str, datetime | None]) -> str | None:
    """The owner may replace a live token, for a machine that was set up anew. But the name
    comes from the machine itself, so the token may be another machine's that has the same
    one, and nobody else would tell that it is shut out from now on."""
    if name not in seen:  # it had expired, so this shuts nobody out
        return None
    last = seen[name]
    used = f"last used {last.astimezone(UTC):%Y-%m-%d %H:%M} UTC" if last else "never seen in use"
    return (
        f"this replaced the live token {name} ({used}). If another machine with the same name "
        "was using it, that one is shut out from now on: give one of the two its own name with "
        "KB_MACHINE and set it up again"
    )


def revoke(project: str, machine: str = "default") -> bool:
    """Revoke the token for one (project, machine). True if one was live. Takes any
    spelling of the project: tokens from before the hooks' rule can still be revoked."""
    proj = (project or "").strip().lower()
    name = principal_name(proj, hook_names.machine_name(machine))
    scope.assert_writable(proj)
    with transaction() as conn:
        row = conn.execute(
            "UPDATE principals SET revoked_at = now() "
            "WHERE name = %s AND revoked_at IS NULL RETURNING id",
            (name,),
        ).fetchone()
    principals._clear_cache()
    return row is not None


def list_for(project: str | None = None) -> list[dict]:
    """Live project tokens the CALLER may see — never any secret."""
    me = scope.current()
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT p.name, p.created_at, p.expires_at, g.project
              FROM principals p
              JOIN principal_grants g ON g.principal_id = p.id AND g.rw
                   AND g.project = split_part(p.name, '@', 1)
             WHERE p.kind = 'token' AND p.revoked_at IS NULL AND p.name LIKE '%%@%%'
             ORDER BY g.project, p.name
            """
        ).fetchall()
    out = []
    for name, created, expires, proj in rows:
        if project is not None and proj != project:
            continue
        if not me.is_owner and proj not in me.read_projects:
            continue
        out.append(
            {
                "name": name,
                "project": proj,
                "machine": name.split("@", 1)[1] if "@" in name else "",
                "created_at": created.isoformat() if created else None,
                "expires_at": expires.isoformat() if expires else None,
                "expired": bool(expires and expires <= datetime.now(UTC)),
            }
        )
    return out
