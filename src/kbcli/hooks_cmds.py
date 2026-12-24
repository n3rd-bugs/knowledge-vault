"""Owner CLI for the signed releases of the session hooks (kbcore.hook_release)."""

import time
from datetime import UTC, datetime

import typer

from kbcore import hook_release
from kbcore.errors import KBError

hooks_app = typer.Typer(help="Signed releases of the session hooks", no_args_is_help=True)


def _fail(err: Exception) -> None:
    typer.secho(f"error: {err}", fg="red", err=True)
    raise typer.Exit(code=1)


def _day(seconds: float) -> str:
    return f"{datetime.fromtimestamp(seconds, UTC):%Y-%m-%d %H:%M} UTC"


def _due(release: hook_release.Release) -> str:
    return _day(release.released + hook_release.WAIT_DAYS * hook_release.DAY)


@hooks_app.command("release")
def release_cmd(
    stable: bool = typer.Option(False, "--stable", help="machines install it at once"),
    only: str = typer.Option("", "--only", help="sign nothing but this version of the files"),
) -> None:
    """Sign the hook files of this checkout; `make deploy` does it. Machines install a release
    by themselves when it is a week old."""
    try:
        done = hook_release.publish(stable, only or None)
    except KBError as e:
        _fail(e)
    if done is None:
        typer.echo("hooks: unchanged since the last release")
        return
    when = "at once" if stable else f"from {_due(done)}"
    typer.echo(f"hooks: released {done.released} (version {done.version}); machines install {when}")
    for old in hook_release.waiting():
        if old.version != done.version:
            typer.echo(
                f"hooks: the older release {old.released} (version {old.version}) still goes out "
                f"on {_due(old)}. If it is bad: uv run kb hooks withdraw {old.released}"
            )


@hooks_app.command("list")
def list_cmd() -> None:
    """The releases, the newest first, and which one machines get now."""
    now = time.time()
    offered, waiting = hook_release.offered(now=now), hook_release.waiting(now)
    for release in hook_release.releases():
        state = "stable" if release.stable else ""
        if release.withdrawn:
            state = "withdrawn"
        elif release.taken_back:
            state = "taken back"
        elif offered and release.released == offered.released:
            state = f"{state}, machines get this one".strip(", ")
        elif release in waiting:
            state = f"waits until {_due(release)}"
        typer.echo(f"{release.released}  {_day(release.released)}  {release.version}  {state}")


@hooks_app.command("withdraw")
def withdraw_cmd(
    released: int = typer.Argument(help="its number in `kb hooks list`"),
) -> None:
    """Offer a bad release to nobody any more. Machines that have it keep it until the next one."""
    try:
        done = hook_release.withdraw(released)
    except KBError as e:
        _fail(e)
    typer.echo(f"hooks: {done.released} (version {done.version}) is withdrawn")
