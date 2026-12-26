"""kbcli.said_cmds — ``kb said``: the words of past conversations (kbcore.said, KB_SAID)."""

from __future__ import annotations

import time

import typer

from kbcli.common import fail
from kbcore import render_said, said
from kbcore.config import settings
from kbcore.errors import KBError

said_app = typer.Typer(help="What was said in past conversations", no_args_is_help=True)

# Half of the time it rests, so that the others get the database and the disk as well.
WORK, REST = 2.0, 2.0
TELL_EVERY = 30.0  # seconds


@said_app.command("build")
def build_cmd() -> None:
    """Cut every conversation that is not cut yet, now and not little by little in kb-worker.

    It rests half of the time and stops when the nightly pass begins. End it with Ctrl-C at any
    moment: the next run, or kb-worker, goes on where it stopped."""
    from kbworker import said_build  # slow to load

    try:
        said.require_on()
    except KBError as e:
        fail(e)
    rows, told = 0, time.monotonic()
    while (done := said_build.build(WORK)).left and not done.night:
        rows += done.rows
        if time.monotonic() - told >= TELL_EVERY:
            typer.echo(f"{rows:,} rows cut")
            told = time.monotonic()
        time.sleep(REST)
    rows += done.rows
    if done.night:
        typer.echo(f"{rows:,} rows cut. The nightly pass is running, so this stops here:")
        typer.echo("run it again afterwards, or leave the rest to kb-worker.")
        raise typer.Exit(code=1)
    said.analyze()
    typer.echo(f"{rows:,} rows cut, none is left")


@said_app.command("show")
def show_cmd(passage: int = typer.Argument(...)) -> None:
    """Show a passage with the three before and the three after it in its session."""
    try:
        passages = said.around(passage)
    except KBError as e:
        fail(e)
    typer.echo(render_said.stretch(passages, passage))


@said_app.command("status")
def status_cmd() -> None:
    """How many rows of the queue are cut, how many wait, and what the passages take."""
    now = said.status()
    typer.echo("switched on" if settings.kb_said else "switched off (KB_SAID)")
    typer.echo(f"rows cut: {now.cut:,}, of these could not be cut: {now.failed:,}")
    typer.echo(f"rows waiting: {now.waiting:,}")
    typer.echo(f"passages: {now.passages:,}, {now.size / 1e6:,.0f} MB with the indexes")


@said_app.command("clear")
def clear_cmd() -> None:
    """Remove all passages. They are copies: the conversations stay in the queue."""
    now = said.status()
    typer.confirm(f"remove {now.passages:,} passages ({now.size / 1e6:,.0f} MB)?", abort=True)
    said.clear_passages()
    if settings.kb_said:
        typer.echo("removed. kb-worker makes them again, because KB_SAID is on")
        return
    typer.echo("removed. kb-worker reads KB_SAID only when it starts: if it has not been restarted")
    typer.echo("since that was switched off, restart it and run this again, or it makes them again")


def search_said(query: str, project: str | None) -> None:
    """``kb search --said``."""
    try:
        waiting = said.waiting(project)
        passages = said.search(query, project=project)
    except KBError as e:
        fail(e)
    typer.echo(render_said.found(passages, project, waiting))
