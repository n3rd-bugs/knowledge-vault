"""kbcli.common — what every command module needs."""

from __future__ import annotations

from typing import NoReturn

import typer


def fail(err: Exception) -> NoReturn:
    """End the command with a clean message instead of a trace."""
    typer.secho(f"error: {err}", fg="red", err=True)
    raise typer.Exit(code=1)
