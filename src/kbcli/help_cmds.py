"""kbcli.help_cmds — `kb eval help-draw`: a count by hand of whether shown notes help (PLAN.md §8).

It prints numbers only, never a word of a case, because its output lands in a transcript.
"""

from __future__ import annotations

from datetime import UTC, datetime

import typer

from kbcli.common import fail
from kbcore.errors import InvalidOperation, KBError


def _day(text: str, option: str) -> datetime:
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        fail(InvalidOperation(f"{option} needs a day like 2026-12-14"))


def help_draw_cmd(
    since: str = typer.Option(..., "--since", help="first day (UTC)"),
    until: str = typer.Option(..., "--until", help="the day after the last one (UTC)"),
    check: bool = typer.Option(
        ..., "--check", help="count how many recall texts find their prompt; write nothing"
    ),
) -> None:
    """Find the prompts that the KB answered with notes, and say how far the log proves it."""
    from kbworker import help_draw

    first, end = _day(since, "--since"), _day(until, "--until")
    if first >= end:
        fail(InvalidOperation("--until must be later than --since"))
    try:
        found = help_draw.collect(first, end)
    except KBError as e:
        fail(e)
    for line in help_draw.figures(found):
        typer.echo(line)
    if why := help_draw.refusal(found):
        fail(InvalidOperation(f"nothing can be drawn: {why}"))
