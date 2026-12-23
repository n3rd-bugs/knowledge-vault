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


def _still_goes_out(one: hook_release.Release, than: hook_release.Release, now: float) -> None:
    """``one`` reaches machines whatever becomes of ``than``: say so, and what would stop it."""
    age = "older" if one.released < than.released else "newer"
    when = "now" if one.is_due(hook_release.WAIT_DAYS, now) else f"on {_due(one)}"
    typer.echo(
        f"hooks: the {age} release {one.released} (version {one.version}) still goes out {when}. "
        f"If it is bad: uv run kb hooks withdraw {one.released}"
    )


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
    now = time.time()
    for old in hook_release.arriving(now):
        if old.version != done.version:
            _still_goes_out(old, done, now)


@hooks_app.command("list")
def list_cmd() -> None:
    """The releases, the newest first, and which one machines get now."""
    now = time.time()
    offered, waiting = hook_release.offered(now=now), hook_release.waiting(now)
    known = hook_release.releases()
    if not known:
        typer.echo("hooks: no signed release yet; `make deploy` makes the first one")
    for release in known:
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
    now = time.time()
    for other in hook_release.waiting(now):
        if other.released < done.released or other.version == done.version:
            _still_goes_out(other, done, now)
    # The same scripts may be there twice: `--stable` releases them once more. And an older release
    # goes out in place of this one: say so unless machines had it before this one took over.
    offered = hook_release.offered(now=now)
    if offered and (
        offered.version == done.version
        or (
            offered.released < done.released
            and offered in hook_release.arriving(min(now, done.due))
        )
    ):
        _still_goes_out(offered, done, now)
