"""kbcli.principal_cmds — owner-local management of grantee credentials.

`kb principal create|grant|revoke|restore|rotate|list` — the ops surface for per-project
sharing (migration 011). Owner-invoked on the host under the owner's ``.env`` (the
CLI defaults to the OWNER scope). All DB work goes through
:mod:`kbcore.principals` service functions (Invariant 2); SECRETS are printed
exactly once, at create/rotate/restore, and NEVER by ``list`` (CLAUDE.md hygiene).
"""

from __future__ import annotations

import typer

from kbcore import group_leftovers, principal_activity, principals
from kbcore.errors import KBError
from kbcore.items import parse_instant

principal_app = typer.Typer(
    help="Manage grantee credentials for per-project sharing", no_args_is_help=True
)


def _fail(err: Exception) -> None:
    typer.secho(f"error: {err}", fg="red", err=True)
    raise typer.Exit(code=1)


@principal_app.command("create")
def create(
    name: str = typer.Argument(..., help="handle / audit label, e.g. alice-laptop"),
    email: str | None = typer.Option(
        None, "--email", help="create a Google-identity grantee (claude.ai / web) with this email"
    ),
    token: bool = typer.Option(
        False, "--token", help="create a kbg_ bearer-token grantee (the default when no --email)"
    ),
    expires: str | None = typer.Option(
        None, "--expires", help="ISO date/timestamp after which the credential stops working"
    ),
    note: str | None = typer.Option(None, "--note", help="free-text note"),
    role: str = typer.Option(
        "reader",
        "--role",
        help="capability bundle: guest, reader, contributor, reviewer (default reader)",
    ),
) -> None:
    """Create a grantee. Prints a fresh kbg_ token ONCE for token grantees (only its
    hash is stored — it is never recoverable). --email makes a Google-identity
    grantee instead (no token). --role picks the feature bundle (tiered access);
    project grants still decide which rows are visible."""
    if email and token:
        _fail(KBError("pass --email OR --token, not both"))
    kind = "google" if email else "token"
    try:
        expires_at = parse_instant(expires, "--expires") if expires else None
        _pid, secret = principals.create_principal(
            name, kind=kind, email=email, expires_at=expires_at, note=note, role=role
        )
    except (KBError, ValueError) as e:
        _fail(e)
    if secret is not None:
        typer.echo(f"created token principal {name!r}")
        typer.secho(
            "token (shown ONCE — store it now, it is not recoverable):", fg="yellow", err=True
        )
        typer.echo(secret)
    else:
        typer.echo(f"created google principal {name!r} for {email}")
    typer.echo("grant it projects with: kb principal grant " + name + " <project> [--rw]")


@principal_app.command("grant")
def grant_cmd(
    name: str = typer.Argument(...),
    project: str = typer.Argument(...),
    rw: bool = typer.Option(False, "--rw", help="allow writes to this project (default read-only)"),
) -> None:
    """Grant a grantee read (or --rw read-write) access to a project."""
    try:
        principals.grant(name, project, rw=rw)
    except (KBError, ValueError) as e:
        _fail(e)
    typer.echo(f"granted {name} {'read-write' if rw else 'read-only'} on {project}")


@principal_app.command("ungrant")
def ungrant_cmd(
    name: str = typer.Argument(...),
    project: str = typer.Argument(...),
) -> None:
    """Remove a grantee's access to a project."""
    try:
        principals.ungrant(name, project)
    except (KBError, ValueError) as e:
        _fail(e)
    typer.echo(f"removed {name}'s grant on {project}")


@principal_app.command("role")
def role_cmd(
    name: str = typer.Argument(...),
    role: str = typer.Argument(..., help="one of: guest, reader, contributor, reviewer"),
) -> None:
    """Change a grantee's role (feature bundle — tiered access, PLAN.md §10). CLI-only:
    the web admin can only pick guest/reader at CREATION and never change a role.
    Takes effect on the next request (principal cache flushed, parity with grant)."""
    try:
        principals.set_role(name, role)
    except (KBError, ValueError) as e:
        _fail(e)
    typer.echo(f"set {name} role to {role}")


@principal_app.command("revoke")
def revoke_cmd(name: str = typer.Argument(...)) -> None:
    """Revoke a grantee. Its credential stops authenticating on the next request
    (within the token cache TTL for kbg_ bearers, immediately for web/OAuth)."""
    try:
        principals.revoke(name)
    except (KBError, ValueError) as e:
        _fail(e)
    typer.echo(f"revoked {name}")


@principal_app.command("restore")
def restore_cmd(
    name: str = typer.Argument(...),
    expires: str | None = typer.Option(
        None, "--expires", help="ISO date/timestamp after which the access ends"
    ),
) -> None:
    """Let a revoked grantee in again, with the grants it had. A token grantee gets a new
    token; the old one stays dead."""
    before = [p for p in principals.list_principals() if p.name == name]
    try:
        ends = parse_instant(expires, "--expires") if expires else None
        secret = principals.restore(name, expires_at=ends)
    except (KBError, ValueError) as e:
        _fail(e)
    (info,) = [p for p in principals.list_principals() if p.name == name]
    grants = ", ".join(f"{proj}{'(rw)' if rw else ''}" for proj, rw in info.grants)
    typer.echo(f"restored {name}  role={info.role}  grants: {grants or '(no grants)'}")
    if info.expires_at:
        typer.echo(f"this access ends on {info.expires_at.date().isoformat()}")
    elif before[0].expires_at:
        typer.echo(
            f"its end date ({before[0].expires_at.date().isoformat()}) has passed and is gone: "
            "this access has no end now. To set one, revoke it and restore it with --expires DATE"
        )
    if info.kind == "google":
        typer.echo(
            "sign-ins from before the revocation work again: a browser until 12 hours after its "
            "sign-in, the KB connector in Claude for up to a year. If a computer was stolen, "
            "revoke again until the KB is removed from that Google account and 12 hours are over"
        )
    _name_leftovers(name)
    if secret:
        typer.echo("new token (shown ONCE):")
        typer.echo(secret)


def _name_leftovers(name: str) -> None:
    """Nothing here may raise: the new token is shown after it, and only once."""
    try:
        rows = group_leftovers.prune(frozenset({name})).rows
    except KBError as e:
        typer.secho(
            f"these reads were not compared with the project groups: {e}", fg="red", err=True
        )
        return
    if rows:
        typer.echo(
            "no group gives it these reads any more (or you gave them by hand): "
            + ", ".join(row.project for row in rows)
        )
        typer.echo(f"take them away with: kb project group prune {name} --apply")


@principal_app.command("rotate")
def rotate_cmd(name: str = typer.Argument(...)) -> None:
    """Mint a new secret for a token grantee; the old one dies immediately. Grants
    and audit history are preserved."""
    try:
        secret = principals.rotate(name)
    except (KBError, ValueError) as e:
        _fail(e)
    typer.echo(f"rotated {name} — new token (shown ONCE):")
    typer.echo(secret)


@principal_app.command("list")
def list_cmd() -> None:
    """List grantees with their grants — never a secret."""
    rows = principals.list_principals()
    if not rows:
        typer.echo("no grantees (the master token + allowlisted owner emails are the owner)")
        return
    for p in rows:
        status = "active"
        if p.revoked_at is not None:
            status = "REVOKED"
        elif p.expires_at is not None:
            status = f"expires {p.expires_at.date().isoformat()}"
        ident = p.email if p.kind == "google" else "token"
        grants = (
            ", ".join(f"{proj}{'(rw)' if rw else ''}" for proj, rw in p.grants) or "(no grants)"
        )
        typer.echo(f"{p.name}  [{p.kind}:{ident}]  role={p.role}  {status}")
        typer.echo(f"    grants: {grants}")
        if p.note:
            typer.echo(f"    note: {p.note}")


@principal_app.command("dormant")
def dormant_cmd(days: int = typer.Option(60, "--days", min=0)) -> None:
    """List live machine tokens without recent signs of use, oldest first."""
    try:
        rows = principal_activity.dormant(days)
    except (KBError, ValueError) as e:
        _fail(e)
    for row in rows:
        seen = row.last_seen.isoformat() if row.last_seen else "never used"
        typer.echo(f"{row.name}  last seen: {seen}")
