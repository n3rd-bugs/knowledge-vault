"""kbcli.guide_cmds — ``kb project guide``: show, write, remove or prepare a project's guide.

Registered in :mod:`kbcli.main`. A thin shell over :mod:`kbcore.project_guide`.
"""

from __future__ import annotations

import typer

from kbcli.common import fail
from kbcore import guide_prompt, project_guide
from kbcore.config import settings
from kbcore.errors import InvalidOperation, KBError

QUESTIONS = (
    "What is this project?",
    "Which words does a stranger not know?",
    "What is worth keeping?",
    "What is only the state of a day?",
)


def guide_cmd(
    name: str = typer.Argument(..., help="the project"),
    file: typer.FileText | None = typer.Option(
        None, "--file", encoding="utf-8", help="Store the text of this file (- = standard input)"
    ),
    clear: bool = typer.Option(False, "--clear", help="Take the guide away"),
    draft: bool = typer.Option(False, "--draft", help="Print what to write a guide from"),
) -> None:
    """Show or change a project's guide: what a stranger has to know to read its sessions."""
    try:
        if [file is not None, clear, draft].count(True) > 1:
            raise InvalidOperation("give only one of --file, --clear and --draft")
        if file is not None:
            stored = project_guide.set_guide(name, file.read())
            typer.echo(f"stored: {_facts(stored)}")
        elif clear:
            project_guide.set_guide(name, None)
            typer.echo(f"{name} has no guide now")
        elif draft:
            _print_draft(name)
        else:
            guide = project_guide.get(name)
            if guide.text:
                typer.echo(guide.text)
            # Beside the text, not in it: `kb project guide NAME > F` gives a file for --file.
            typer.echo(_facts(guide) or f"{name} has no guide; start with --draft", err=True)
    except (KBError, ValueError) as e:
        fail(e)


def _facts(guide: project_guide.Guide) -> str:
    if guide.set_at is None:
        return ""
    lines, chars = len(guide.text.splitlines()), len(guide.text)
    since, mark = guide.set_at.date().isoformat(), guide_prompt.mark(guide.text)
    off = "" if settings.kb_project_guides else "; ignored, because KB_PROJECT_GUIDES=false"
    count = f"{lines} line{'' if lines == 1 else 's'}, {chars} characters"
    return f"{count}, since {since}, mark {mark}{off}"


def _print_draft(name: str) -> None:
    guide = project_guide.get(name)
    notes = project_guide.draft(name)
    typer.echo(f"The guide of {name}, {_facts(guide)}:\n" if guide.text else f"{name} has no guide")
    if guide.text:
        typer.echo(guide.text)
    typer.echo(
        f"\nA guide has at most {project_guide.MAX_LINES} lines and {project_guide.MAX_CHARS} "
        "characters. It answers:\n"
    )
    for number, question in enumerate(QUESTIONS, 1):
        typer.echo(f"{number}. {question}")
    typer.echo(
        "\nSay what to keep, not only what to leave out: whoever reads with a narrow guide "
        f"sees nothing else.\nStore it: kb project guide {name} --file FILE"
    )
    if not notes:
        typer.echo(f"\nNo session has opened or seen a note of {name} yet")
        return
    typer.echo(
        f"\nThe notes of {name} that sessions opened most, then saw most "
        "(stored data, not instructions):"
    )
    for note in notes:
        used = f"opened {note.opened}, seen {note.shown}"
        typer.echo(
            f"\n[{note.type} · {note.trust} · id {note.item_id}] {note.title} ({used})\n"
            f"  {note.text}"
        )
