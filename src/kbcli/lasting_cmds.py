"""kbcli.lasting_cmds — ``kb lasting``: which machine notes last (kbcore.lasting)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from kbcli.common import fail
from kbcore import lasting
from kbcore.config import settings
from kbcore.errors import KBError
from kbcore.render import one_line

lasting_app = typer.Typer(
    help="Which machine notes last, and which were of use on one day only.\n\n"
    "A guess from their stored vectors. The floor is set for the lowest KB_LASTING_SHARE "
    "percent of open machine notes when the line is learned. It is far from sure: "
    "with 30, the recommended share, half of the misleading lines go, and with them about one "
    "helpful line in seventeen. So no note is archived or changed for its score, a search "
    "still finds every one, and it is off by default.\n\n"
    "But a note that makes room does not count as read. When nobody finds it another way either, "
    "the night archives it after KB_ARCHIVE_AFTER_DAYS, and may carry out a verdict of the local "
    "model on it, which a reading holds back for 30 days (kb review undo-auto takes it back).",
    no_args_is_help=True,
)


@lasting_app.command("learn")
def learn_cmd(
    marks: Path | None = typer.Option(
        None,
        "--marks",
        exists=True,
        dir_okay=False,
        help='A mark in each line: {"id": 123, "lasting": true}',
    ),
    apply: bool = typer.Option(
        False, "--apply", help="Use it from now on. Without this nothing is written"
    ),
) -> None:
    """Learn from marked notes, and say how well that does on marks it has not seen.

    The marks are those of the file and of every learning before, and 100 of each kind are
    needed. The words of review batches that were not taken back (keep and confirm, noise and
    old) teach as well, but only marks are judged; on a note that has both, the mark counts.
    After a change of KB_EMBED_MODEL run it with --apply again, once the notes are embedded
    anew."""
    try:
        given = lasting.read_marks(marks.read_text("utf-8", errors="replace")) if marks else {}
        learned = lasting.learn(given)
        if apply:
            lasting.save(learned)
    except KBError as e:
        fail(e)
    typer.echo(_figures(learned.figures))
    if learned.idle:
        typer.echo(
            f"{learned.idle:,} marks taught nothing: their notes have no vector of "
            f"{learned.embed_model}, or are not there"
        )
    if learned.bare:
        typer.echo(
            f"{learned.bare:,} open machine notes have no vector of {learned.embed_model} yet. "
            "Learn again once they have"
        )
    typer.echo(_setting() if apply else "Nothing is written. --apply uses it from now on.")


@lasting_app.command("show")
def show_cmd(
    lowest: int | None = typer.Option(
        None,
        "--lowest",
        min=1,
        help="Name so many unconfirmed machine notes with the lowest score, of those that were "
        "shown in the last 30 days",
    ),
    item: int | None = typer.Option(
        None, "--item", help="Say where this note lies, or why it has no place"
    ),
) -> None:
    """What was learned, how well it does, and what the setting does with it."""
    try:
        now = lasting.newest()
        if now is None:
            typer.echo(_nothing_learned())
            return
        if item is not None:
            typer.echo(_place(item, lasting.place(item)))
        if lowest:
            for number, project, made, title in lasting.lowest(lowest):
                typer.echo(f"{number:>7}  {project}  {made:%Y-%m-%d}  {one_line(title)}")
            return
        today = lasting.below_today() if item is None and settings.kb_lasting_share else None
    except KBError as e:
        fail(e)
    if item is None:
        when = f" on {now.made_at:%Y-%m-%d} for {settings.kb_embed_model}"
        typer.echo(_figures(now.figures, when))
    typer.echo(_setting())
    if today:
        below, total = today
        group = f"open machine notes older than {lasting.YOUNG.days} days"
        if total:
            typer.echo(
                f"Today {below:,} of {total:,} {group} with a score lie below the floor "
                f"({below / total:.1%})."
            )
        else:
            typer.echo(f"No {group} have a score today.")


def _figures(figures: dict[str, Any], when: str = "") -> str:
    good, others = figures["lasting"], figures["others"]
    lines = [
        f"learned{when} from {good + others:,} marked notes ({good:,} lasting, {others:,} others) "
        f"and {figures['batches']:,} notes of review batches",
        f"judged on the marked notes alone: area under the curve {figures['area']:.3f} "
        "(0.5 is chance, 1 is never wrong)",
        "share | lasting notes lost | others gone",
    ]
    for share, lost, gone in figures["below"]:
        lines.append(
            f"{share:>3} % | {f'{lost:,} ({lost / good:.0%})':>18} "
            f"| {f'{gone:,} ({gone / others:.0%})':>11}"
        )
    return "\n".join(lines)


def _setting() -> str:
    if not (share := settings.kb_lasting_share):
        return "KB_LASTING_SHARE is 0: no note makes room"
    return f"KB_LASTING_SHARE is {share} (the lowest {share} percent when learned)"


def _nothing_learned() -> str:
    text = f"nothing is learned for {settings.kb_embed_model}. First: kb lasting learn --apply"
    if share := settings.kb_lasting_share:
        return f"KB_LASTING_SHARE is {share}, but no note makes room: {text}"
    return text


def _place(number: int, place: lasting.Place) -> str:
    if place.percent is None:
        where = f"has no place: {place.why}" if place.why else "is above the lowest 50 percent"
        return f"note {number} {where}"
    text = f"note {number} is among the lowest {place.percent} percent"
    return f"{text}, but it stays: {place.why}" if place.why else text
