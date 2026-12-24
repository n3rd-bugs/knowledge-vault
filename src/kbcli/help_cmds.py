"""kbcli.help_cmds — `kb eval help-draw` and `help-score`: did the shown notes help? (PLAN.md §8)

A count by hand: the first command draws real cases into a private folder, Claude judges mark
them, the second one makes a table of the marks. Neither prints a word of a case, because their
output lands in a transcript.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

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
        False, "--check", help="only count how many recall texts find their prompt"
    ),
    out: Path | None = typer.Option(
        None, "--out", help="a new folder for the cases, outside every repository"
    ),
    golden: Path | None = typer.Option(
        None, "--golden", help="the file of the search test, whose questions no case may hold"
    ),
    own: str = typer.Option(
        "", "--own", help="the project of the KB itself: no case above its share"
    ),
) -> None:
    """Draw 100 real cases and 40 new notes for judges: did the notes that the KB showed help?"""
    from kbworker import help_draw, help_pack, help_score

    first, end = _day(since, "--since"), _day(until, "--until")
    if first >= end:
        fail(InvalidOperation("--until must be later than --since"))
    if check == (out is not None):
        fail(InvalidOperation("choose one: --check, or --out with a folder"))
    try:
        if out:  # before the long reading
            help_pack.check_folder(out)
            questions = help_draw.questions(golden)
        found = help_draw.collect(first, end)
        for line in help_draw.figures(found):
            typer.echo(line)
        if why := help_draw.refusal(found):
            raise InvalidOperation(f"nothing can be drawn: {why}")
        if out:
            drawn = help_draw.draw(found, questions, own)
            help_pack.write_pack(out, found, drawn, own)
            for line in help_draw.drawn_figures(drawn, own):
                typer.echo(line)
            typer.echo(f"written to {out}. One agent for each of these orders, the two for")
            typer.echo("cases_1.md first; then kb eval help-score says how far they agree:")
            for line in help_score.orders(out, drawn):
                typer.echo(line)
    except KBError as e:
        fail(e)


def help_score_cmd(
    folder: Path = typer.Argument(..., help="the folder of kb eval help-draw"),
    own: str = typer.Option("", "--own", help="the project of the KB itself, if not as drawn"),
) -> None:
    """Check the marks of the judges and print the result, or what is still missing (exit 2)."""
    from kbworker import help_score

    try:
        done, lines = help_score.score(folder, own)
    except KBError as e:
        done, lines = False, [f"error: {e}"]
    for line in lines:
        typer.echo(line)
    if not done:
        raise typer.Exit(code=2)
