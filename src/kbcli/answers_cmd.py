"""kbcli.answers_cmd — ``kb answers``: what was answered in question dialogs (read-only).

A thin shell over :mod:`kbworker.answers` and :mod:`kbcore.answers` (Invariant 2 — no SQL here).
"""

from __future__ import annotations

import re
from collections import Counter

import typer

from kbcli.common import fail
from kbcore import answers as notes
from kbcore.answers import Answer, Note
from kbcore.config import settings
from kbcore.errors import KBError
from kbcore.read_mask import hidden

#: What a terminal obeys instead of showing it. Any machine can send such a text.
_CONTROL = re.compile(r"\r(?!\n)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def answers_cmd(
    days: int = typer.Option(14, "--days", min=1, help="sessions that arrived in the last N days"),
    project: str | None = typer.Option(None, "--project", "-p"),
    ids: bool = typer.Option(
        False, "--ids", help="only the numbers of all notes made of answers and still in use"
    ),
) -> None:
    """What was answered in the question dialogs of Claude Code, word for word, with the number of
    its note or why there is none. Reads the queue, which takes a while, and changes nothing.

    kb archive $(kb answers --ids) --reason "..." takes all these notes out of use again."""
    from kbworker import answers

    try:
        if ids:
            for item_id in notes.ids(project):
                typer.echo(item_id)
            return
        found = [a for a in answers.arrived(days) if project in (None, a.project)]
        made = notes.notes({a.uri for a in found if a.uri})
        first = notes.first_id(answers.FIRST_DAYS)
    except KBError as e:
        fail(e)
    states = [
        _state(a, made.get(a.uri), answers.machine(a.sent_by), a.queue_id < first) for a in found
    ]
    dialogs = len({a.uri.partition("#")[0] for a in found})
    typer.echo(
        f"{len(found)} answers in {dialogs} dialogs of the sessions that arrived in the last "
        f"{days} days"
    )
    for kind, n in Counter(kind for kind, _ in states).most_common():
        typer.echo(f"{n:>6}  {kind}")
    for answer, (_, state) in zip(found, states, strict=True):
        where = answers.machine(answer.sent_by) or f"{answer.sent_by or 'unknown'} (no machine)"
        head = f"{answer.given_at:%Y-%m-%d}  {answer.project}  {where}  [{state}]"
        typer.echo("\n" + _CONTROL.sub("\ufffd", hidden(f"{head}\n{answer.quote}")))


def _state(answer: Answer, note: Note | None, machine: str, too_old: bool) -> tuple[str, str]:
    """What became of an answer: for the totals, and for its own line."""
    if note is not None:
        if note.status == "active":
            return "are notes", f"note {note.item_id}"
        after = f" by {note.replaced_by}" if note.replaced_by else ""
        return f"are notes, {note.status}", f"note {note.item_id}, {note.status}{after}"
    if answer.no_note:
        why = f"no note: {answer.no_note}"
    elif machine not in settings.answer_machines:
        why = f"no note: KB_ANSWER_MACHINES does not name {machine or 'their machine'}"
    elif too_old:
        why = "no note: it came in too long ago"
    else:
        why = "no note yet: kb-worker makes it within ten minutes, or its log says why not"
    return why, why
