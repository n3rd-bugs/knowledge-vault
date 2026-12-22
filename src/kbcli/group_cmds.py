"""Owner CLI for project group grants."""

from datetime import datetime

import typer

from kbcore import group_leftovers, project_groups, scope
from kbcore.errors import KBError

group_app = typer.Typer(help="Manage project group reads", no_args_is_help=True)


def _fail(err: Exception) -> None:
    typer.secho(f"error: {err}", fg="red", err=True)
    raise typer.Exit(code=1)


@group_app.command("list")
def list_cmd() -> None:
    """The groups declared in KB_PROJECT_GROUPS and their projects."""
    try:
        scope.require_owner("project groups")
        for name, members in sorted(project_groups.groups().items()):
            typer.echo(f"{name}: {', '.join(sorted(members))}")
    except KBError as e:
        _fail(e)


@group_app.command("show")
def show_cmd(group: str) -> None:
    """Members with their active items, member tokens, reads still missing and reads left over."""
    try:
        result = project_groups.status(group)
    except KBError as e:
        _fail(e)
    for member, count in result.members.items():
        typer.echo(f"{member}: {count} active items")
    dormant = {row.name for row in result.dormant}
    activity = {row.name: row.last_seen for row in result.activity}
    for token in result.tokens:
        state = " (dormant, skipped)" if token in dormant else ""
        typer.echo(f"token: {token}{state}  last seen: {_seen(activity[token])}")
    for row in result.drift:
        typer.echo(f"missing: {row.principal} -> {row.project}")
    for row in result.leftovers:
        typer.echo(f"left over, not in this list: {row.principal} -> {row.project}")
    if result.leftovers:
        names = " ".join(sorted({row.principal for row in result.leftovers}))
        typer.echo(f"take them away with: kb project group prune {names} --apply")
    for row in result.foreign_writes:
        typer.echo(
            f"may also WRITE outside this list, given by hand: {row.principal} -> {row.project} "
            "(kb principal ungrant)"
        )


def _seen(seen: datetime | None) -> str:
    return seen.isoformat() if seen else "never used"


def _run(group: str, apply: bool, *, remove: bool, include_dormant: bool = False) -> None:
    try:
        result = (
            project_groups.unsync(group, apply=apply)
            if remove
            else project_groups.sync(group, apply=apply, include_dormant=include_dormant)
        )
    except KBError as e:
        _fail(e)
    for row in result.rows:
        suffix = "" if remove else f"  last seen: {_seen(row.last_seen)}"
        typer.echo(f"{row.principal} -> {row.project}{suffix}")
    done = "removed" if remove else "added"
    if apply:
        typer.echo(f"{len(result.rows)} read grant(s) {done}")
    else:
        typer.echo(f"dry run: {len(result.rows)} read grant(s) would be {done}; add --apply")


@group_app.command("sync")
def sync_cmd(
    group: str,
    apply: bool = typer.Option(False, "--apply"),
    include_dormant: bool = typer.Option(False, "--include-dormant"),
) -> None:
    """Give every member token read access to the other members (dry run first)."""
    _run(group, apply, remove=False, include_dormant=include_dormant)


@group_app.command("unsync")
def unsync_cmd(group: str, apply: bool = typer.Option(False, "--apply")) -> None:
    """Take those reads away again; rw grants are never touched (dry run first)."""
    _run(group, apply, remove=True)


@group_app.command("prune")
def prune_cmd(
    tokens: list[str] = typer.Argument(None, help="only these tokens, as PROJECT@MACHINE"),
    every: bool = typer.Option(False, "--all", help="every read that is listed"),
    apply: bool = typer.Option(False, "--apply"),
) -> None:
    """Take away reads that KB_PROJECT_GROUPS no longer explains (dry run first).

    They stay behind when a project leaves a group. A read that you gave by hand looks the
    same, so --apply wants the tokens by name, or --all."""
    if apply and not tokens and not every:
        _fail(ValueError("name the tokens, or add --all"))
    try:
        rows = group_leftovers.prune(frozenset(tokens or ()), apply=apply).rows
    except KBError as e:
        _fail(e)
    for row in rows:
        typer.echo(f"{row.principal} -> {row.project}")
    if apply:
        typer.echo(f"{len(rows)} read grant(s) removed")
    else:
        typer.echo(
            f"dry run: {len(rows)} read grant(s) would be removed; "
            "add --apply and the tokens to clear, or --apply --all"
        )
