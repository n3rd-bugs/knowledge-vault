"""kbcli.batch_cmds — `kb review batch`: machine notes for Claude Code or Codex to judge (§7.4).

The owner says "do the triage" in one of the two, and that session runs these commands (the
instructions are contrib/claude/kb-triage and contrib/codex/kb-triage). So what they print says
what comes next, with every file name in it. The text itself goes into a private folder and not
onto the screen: it is long, and only the model that judges has to read it.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import typer

from kbcli.common import fail
from kbcore import review_batch
from kbcore.config import settings
from kbcore.errors import KBError

#: Codex sets these for the commands that it runs. What is read there goes to OpenAI, so then
#: only the projects that Codex may see are in the text, whatever --for says.
_INSIDE_CODEX = ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED")
_OWN_FILE = re.compile(r"[0-9a-f]{6}(\.answer)?\.txt")


def _folder() -> Path:
    """Where the texts and answers lie. They hold notes of every project, so nobody else may
    read them, and they go after a week."""
    folder = settings.kb_state_dir.expanduser() / "triage"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    oldest = time.time() - review_batch.LIFETIME.total_seconds()
    for path in folder.iterdir():
        if _OWN_FILE.fullmatch(path.name) and path.stat().st_mtime < oldest:
            path.unlink(missing_ok=True)
    return folder


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)


def review_batch_cmd(
    n: int | None = typer.Option(
        None, "--n", help="at most so many notes (default, and never more: KB_REVIEW_BATCH_MAX)"
    ),
    project: str | None = typer.Option(None, "--project", help="only this project's notes"),
    order: str = typer.Option("shown", "--order", help=f"one of: {', '.join(review_batch.ORDERS)}"),
    reader: str = typer.Option(
        review_batch.CLAUDE, "--for", help="who judges: claude, or codex (KB_REVIEW_CODEX_PROJECTS)"
    ),
) -> None:
    """Write the next machine notes for Claude Code or Codex to judge, the most shown first.

    Changes no note. Without --n, --project and --order it goes on with a batch that was left
    without an answer: one that is older than an hour, because a younger one may be at work.
    """
    if any(os.environ.get(name) for name in _INSIDE_CODEX):
        reader = review_batch.CODEX
    try:
        folder = _folder()
        if n is None and project is None and order == "shown" and _go_on(folder, reader):
            return
        batch = review_batch.open_batch(n, project, order, reader)
    except KBError as e:
        fail(e)
    if batch is None:
        typer.echo(
            "nothing to judge: no machine note waits, or each was in a batch of the last 24 hours"
        )
        return
    _write_private(folder / f"{batch.code}.txt", batch.text)
    share = f" ({batch.shown / batch.places:.0%})" if batch.places else ""
    typer.echo(
        f"batch {batch.code}: {batch.rows} notes to judge. They took {batch.shown} of the "
        f"{batch.places} places that notes had in results and prompts in the last 30 days{share}"
    )
    _next_step(folder, batch.code, reader)


def _go_on(folder: Path, reader: str) -> bool:
    """Hand out the oldest batch again that has its text here and no answer."""
    for code in review_batch.unfinished(reader):
        path = folder / f"{code}.txt"
        if path.is_file():
            review_batch.hand_out_again(code)
            path.touch()  # its week begins again as well
            typer.echo(f"batch {code}: it was not finished, go on with it")
            _next_step(folder, code, reader)
            return True
    return False


def _next_step(folder: Path, code: str, reader: str) -> None:
    text, answer = folder / f"{code}.txt", folder / f"{code}.answer.txt"
    typer.echo(f"text: {text}\nanswer: {answer}")
    if reader == review_batch.CODEX:
        typer.echo(
            "Codex can judge it alone: codex exec --ephemeral --ignore-user-config "
            f"--skip-git-repo-check --sandbox read-only -C {folder} -o {answer} - < {text}"
        )
