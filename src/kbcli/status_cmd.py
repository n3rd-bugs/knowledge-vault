"""kbcli.status_cmd — `kb status`: where every session stands (kbcore.session_board)."""

from __future__ import annotations

import typer

from kbcli.common import fail
from kbcore import session_board, session_state
from kbcore.errors import KBError


def status_cmd(
    project: str | None = typer.Option(
        None, "--project", "-p", help="only this project, with longer texts"
    ),
    fill: int | None = typer.Option(
        None,
        "--fill",
        min=1,
        metavar="DAYS",
        help="first read what arrived in the last DAYS days: once, after switching it on",
    ),
) -> None:
    """Where every Claude session stands, and which ones wait for you."""
    try:
        if fill is not None:
            typer.echo(f"read {session_state.fill(fill)} piece(s) of sessions", err=True)
        typer.echo(session_board.as_text(session_board.board("cli.status", project)))
    except KBError as e:
        fail(e)
