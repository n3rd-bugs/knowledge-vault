"""kbcli.answers_cmd — ``kb answers``: what was answered in question dialogs (read-only).

A thin shell over :mod:`kbworker.answers` (Invariant 2 — no SQL here).
"""

from __future__ import annotations

from collections import Counter

import typer

from kbcli.common import fail
from kbcore.answers import Answer
from kbcore.errors import KBError
from kbcore.read_mask import hidden


def answers_cmd(
    days: int = typer.Option(14, "--days", min=1, help="sessions that arrived in the last N days"),
    project: str | None = typer.Option(None, "--project", "-p"),
) -> None:
    """What was answered in the question dialogs of Claude Code, word for word, and which of it
    can become a note. Reads the queue, which takes a while, and changes nothing."""
    from kbworker import answers

    try:
        found = [a for a in answers.arrived(days) if project in (None, a.project)]
    except KBError as e:
        fail(e)
    typer.echo(_totals(found, days))
    for answer in found:
        typer.echo("\n" + hidden(_shown(answer, answers.machine(answer.sent_by))))


def _totals(found: list[Answer], days: int) -> str:
    dialogs = len({a.uri.partition("#")[0] for a in found})
    why = Counter(a.no_note for a in found if a.no_note)
    line = (
        f"{len(found)} answers in {dialogs} dialogs of the sessions that arrived in the last "
        f"{days} days; {len(found) - why.total()} can become a note"
    )
    return line + "".join(f"\n{n:>6}  not: {reason}" for reason, n in why.most_common())


def _shown(a: Answer, machine: str) -> str:
    where = machine or f"{a.sent_by or 'unknown sender'} (names no machine)"
    note = f"no note: {a.no_note}" if a.no_note else "can become a note"
    return f"{a.given_at:%Y-%m-%d}  {a.project}  {where}  [{note}]\n{a.quote}"
