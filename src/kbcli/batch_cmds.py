"""kbcli.batch_cmds — `kb review batch`, `verdicts` and `batches`: machine notes that Claude Code
or Codex judges (§7.4).

The owner says "do the triage" in one of the two, and that session runs these commands (the
instructions are contrib/claude/kb-triage and contrib/codex/kb-triage). So what they print says
what comes next, with every file name in it. The text itself goes into a private folder and not
onto the screen: it is long, and only the model that judges has to read it.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
import time
from pathlib import Path

import typer

from kbcli.common import fail
from kbcore import review_batch, review_batch_report, review_verdicts
from kbcore.config import settings
from kbcore.errors import InvalidOperation, KBError

#: Codex sets these for the commands that it runs. What is read there goes to OpenAI, so then a
#: text and a dry run show only the projects that Codex may see, whatever --for says.
_INSIDE_CODEX = ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED")
_CODE = re.compile(r"[0-9a-f]{6}")
_OWN_FILE = re.compile(r"[0-9a-f]{6}(\.answer|\.refused)?\.txt")


def _inside_codex() -> bool:
    return any(os.environ.get(name) for name in _INSIDE_CODEX)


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
    if _inside_codex():
        reader = review_batch.CODEX
    try:
        folder = _folder()
        if n is None and project is None and order == "shown" and _go_on(folder, reader):
            return
        batch = review_batch.open_batch(n, project, order, reader)
    except KBError as e:
        fail(e)
    if batch is None:
        typer.echo(review_batch_report.nothing(project, reader))
        return
    _write_private(folder / f"{batch.code}.txt", batch.text)
    share = f" ({batch.shown / batch.places:.0%})" if batch.places else ""
    typer.echo(
        f"batch {batch.code}: {batch.rows} notes to judge. They took {batch.shown} of the "
        f"{batch.places} places that notes had in results and prompts in the last 30 days{share}"
    )
    _next_step(folder, batch.code, reader)


def _go_on(folder: Path, reader: str) -> bool:
    """Go on with the oldest batch that was left: with its answer, if there is one, else with
    its text. A text whose answer was refused is not judged again unasked: it could stand in the
    way of all others for ever."""
    for code, worth_reading in review_batch.unfinished(reader).items():
        text, answer, refused = _paths(folder, code)
        if answer.is_file():
            typer.echo(f"batch {code}: it is judged, but the answer was not carried out")
            _next_step(folder, code, reader, judged=True)
            return True
        if worth_reading and text.is_file() and not refused.is_file():
            review_batch.hand_out_again(code)
            text.touch()  # its week begins again as well
            typer.echo(f"batch {code}: it was not finished, go on with it")
            _next_step(folder, code, reader)
            return True
    return False


def _paths(folder: Path, code: str) -> tuple[Path, Path, Path]:
    """The text, its answer, and an answer that was refused."""
    return tuple(folder / f"{code}{kind}.txt" for kind in ("", ".answer", ".refused"))


def _next_step(folder: Path, code: str, reader: str, judged: bool = False) -> None:
    text, answer, _refused = _paths(folder, code)
    if not judged:
        typer.echo(f"text: {text}")
    typer.echo(f"answer: {answer}")
    if reader == review_batch.CODEX and not judged:
        # What the notes say could talk this Codex into something, and in the folder above lie the
        # texts of other projects: it works in an empty one, without a shell and the user's apps.
        empty = folder / "empty"
        empty.mkdir(exist_ok=True)
        typer.echo(
            "judge: codex exec --ephemeral --ignore-user-config --skip-git-repo-check "
            "--disable shell_tool --disable apps --sandbox read-only "
            f"-C {empty} -o {answer} - < {text}"
        )
    typer.echo(f"then: kb review verdicts {code} --by MODEL")


def review_verdicts_cmd(
    source: str = typer.Argument(
        ..., metavar="ANSWER", help="the code of a batch that has an answer, a file, or - (stdin)"
    ),
    by: str = typer.Option(..., "--by", help="the model that judged, for example sonnet"),
    apply: bool = typer.Option(False, "--apply", help="carry it out (default: a dry run)"),
    check: str | None = typer.Option(None, "--check", help="the word from the preview"),
    refuse: bool = typer.Option(
        False, "--refuse", help="set the answer aside: the notes come in another batch"
    ),
) -> None:
    """Show what the verdicts on a batch would do, and with --apply --check WORD do it.

    keep closes the row; noise, wrong and old archive the note; dup folds it into its copy;
    confirm leaves it to you (`kb review list --show confirm`). No verdict confirms a note, and
    `kb review undo-auto --batch CODE` takes the whole batch back. A second --apply after a cut
    goes on where the first one stopped. If you do not want what a dry run shows, --refuse sets
    the answer aside; else `kb review batch` offers it again on another day.
    """
    try:
        if apply and refuse:
            raise InvalidOperation("say --apply or --refuse, one of the two")
        by, folder = review_verdicts.judge(by), _folder()
        code, second = _batch_of(folder, source)
        if refuse:
            if second is not None:
                raise InvalidOperation(f"batch {code} has another answer: say --refuse {code}")
            _set_aside(folder, code)
            typer.echo(f"batch {code} is set aside, its open notes come in another after a day")
            return
        todo = _plan(folder, code, by, second)
        if not apply:
            typer.echo(review_batch_report.preview(todo))
            if second is not None:
                typer.echo(f"This is a second answer. The first one stays: {_answer(folder, code)}")
            named = code if second is None else shlex.quote(source)
            typer.echo(
                f"carry it out with: kb review verdicts {named} --by {by} "
                f"--apply --check {todo.check}"
            )
            return
        if check != todo.check:
            raise InvalidOperation(review_verdicts.CHECK_FIRST)
        # Before the first change, so that it is on the screen if the run is cut off.
        typer.echo(f"take this batch back with: {review_batch_report.undo(code)}")
        raced = review_verdicts.apply(todo)
    except KBError as e:
        fail(e)
    for path in _paths(folder, code):
        path.unlink(missing_ok=True)
    typer.echo(review_batch_report.result(code, raced))


def _batch_of(folder: Path, source: str) -> tuple[str, str | None]:
    """The code of the batch, and the text of a second answer. An answer from elsewhere is kept
    in the folder, so that the code is enough from then on. If another one lies there already,
    that one stays: who looks at a second opinion has not decided against the first."""
    reader = review_batch.CODEX if _inside_codex() else review_batch.CLAUDE
    if _CODE.fullmatch(source):
        review_verdicts.rows_of(source, reader)  # refuses one that takes no answer any more
        return source, None
    try:
        text = sys.stdin.read() if source == "-" else Path(source).expanduser().read_text("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise InvalidOperation(f"the answer cannot be read: {e}") from e
    code = review_verdicts.code_of(text)
    review_verdicts.rows_of(code, reader)
    asked, answer, _refused = _paths(folder, code)
    if asked.is_file() and text == asked.read_text("utf-8"):  # an answer may be there already
        raise InvalidOperation(
            f"that is the text of batch {code}. Its answer belongs into {answer}"
        )
    if answer.is_file() and answer.read_text("utf-8", errors="replace") != text:
        return code, text
    _write_private(answer, text)
    return code, None


def _plan(folder: Path, code: str, by: str, second: str | None) -> review_verdicts.Plan:
    """What the answer in the folder would do, or the ``second`` one from elsewhere."""
    text = second
    if text is None:
        text = _answer(folder, code).read_text("utf-8", errors="replace")
    try:
        return review_verdicts.plan(review_verdicts.check(text, code), by)
    except InvalidOperation:
        if second is None:
            _set_aside(folder, code)
        raise


def _answer(folder: Path, code: str) -> Path:
    answer = _paths(folder, code)[1]
    if not answer.is_file():
        raise InvalidOperation(f"batch {code} has no answer yet, it belongs into {answer}")
    return answer


def _set_aside(folder: Path, code: str) -> None:
    """A refused answer makes room for the next: the text can be judged again."""
    _answer(folder, code).replace(_paths(folder, code)[2])


def review_batches_cmd() -> None:
    """Every batch: who judged it, what it did and freed, and the known answers."""
    try:
        typer.echo(review_batch_report.table())
    except KBError as e:
        fail(e)
