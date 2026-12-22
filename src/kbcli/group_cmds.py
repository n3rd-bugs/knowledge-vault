"""Owner CLI for project group grants."""

import typer

from kbcore import project_groups, scope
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
    """Members with their active items, member tokens, and reads still missing."""
    try:
        result = project_groups.status(group)
    except KBError as e:
        _fail(e)
    for member, count in result.members.items():
        typer.echo(f"{member}: {count} active items")
    for token in result.tokens:
        typer.echo(f"token: {token}")
    for row in result.drift:
        typer.echo(f"missing: {row.principal} -> {row.project}")


def _run(group: str, apply: bool, *, remove: bool) -> None:
    try:
        result = (project_groups.unsync if remove else project_groups.sync)(group, apply=apply)
    except KBError as e:
        _fail(e)
    for row in result.rows:
        typer.echo(f"{row.principal} -> {row.project}")
    done = "removed" if remove else "added"
    if apply:
        typer.echo(f"{len(result.rows)} read grant(s) {done}")
    else:
        typer.echo(f"dry run: {len(result.rows)} read grant(s) would be {done}; add --apply")


@group_app.command("sync")
def sync_cmd(group: str, apply: bool = typer.Option(False, "--apply")) -> None:
    """Give every member token read access to the other members (dry run first)."""
    _run(group, apply, remove=False)


@group_app.command("unsync")
def unsync_cmd(group: str, apply: bool = typer.Option(False, "--apply")) -> None:
    """Take those reads away again; rw grants are never touched (dry run first)."""
    _run(group, apply, remove=True)
