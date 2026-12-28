"""kbcli.batch_cmds — `kb review batch`, `verdicts` and `batches`: machine notes that Claude Code
or Codex judges (§7.4).

The owner says "do the triage" in one of the two, and that session runs these commands (the
instructions are contrib/claude/kb-triage and contrib/codex/kb-triage). So what they print says
what comes next, with every file name in it. The text itself goes into a private folder and not
onto the screen: it is long, and only the model that judges has to read it. ``--all`` does the
same with many batches at once (:mod:`kbcli.batch_all_cmds`).
"""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

import typer

from kbcli import batch_all_cmds, batch_files
from kbcli.common import fail
from kbcore import (
    review_answer,
    review_batch,
    review_batch_report,
    review_pairs_report,
    review_verdicts,
)
from kbcore.errors import InvalidOperation, KBError

_CODE = re.compile(r"[0-9a-f]{6}")


def review_batch_cmd(
    n: int | None = typer.Option(
        None, "--n", help="at most so many notes (default, and never more: KB_REVIEW_BATCH_MAX)"
    ),
    project: str | None = typer.Option(None, "--project", help="only this project's notes"),
    order: str = typer.Option("shown", "--order", help=f"one of: {', '.join(review_batch.ORDERS)}"),
    reader: str = typer.Option(
        review_batch.CLAUDE, "--for", help="who judges: claude, or codex (KB_REVIEW_CODEX_PROJECTS)"
    ),
    everything: bool = typer.Option(
        False, "--all", help="every note that a session was shown in the last 30 days, in batches"
    ),
) -> None:
    """Write the next machine notes for Claude Code or Codex to judge, the most shown first.

    Changes no note. Without --n, --project and --order it goes on with a batch that was left
    without an answer: one that is older than an hour, because a younger one may be at work.
    With --all the batches that were left come first, also the young ones, and the open pairs of
    notes that contradict each other come last, in batches of their own.
    """
    reader = batch_files.reader(reader)
    try:
        folder = batch_files.folder()
        if everything:
            if n is not None or order != "shown":
                raise InvalidOperation(
                    "--all goes with --project and --for, not with --n or --order"
                )
            batch_all_cmds.hand_out(folder, project, reader)
            return
        if n is None and project is None and order == "shown" and _go_on(folder, reader):
            return
        batch = review_batch.open_batch(n, project, order, reader)
    except KBError as e:
        fail(e)
    if batch is None:
        typer.echo(review_batch_report.nothing(project, reader))
        return
    batch_files.write_private(folder / f"{batch.code}.txt", batch.text)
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
        text, _answer, refused = batch_files.paths(folder, code)
        if batch_files.answer_if_any(folder, code):
            typer.echo(f"batch {code}: it is judged, but the answer was not carried out")
            _next_step(folder, code, reader, judged=True)
            return True
        if worth_reading and text.is_file() and not refused.is_file():
            batch_files.renew(folder, code)
            typer.echo(f"batch {code}: it was not finished, go on with it")
            _next_step(folder, code, reader)
            return True
    return False


def _next_step(folder: Path, code: str, reader: str, judged: bool = False) -> None:
    batch_files.show(folder, code, reader, judged)
    typer.echo(f"then: kb review verdicts {code} --by MODEL")


def review_verdicts_cmd(
    source: str | None = typer.Argument(
        None, metavar="ANSWER", help="the code of a batch that has an answer, a file, or - (stdin)"
    ),
    by: str = typer.Option(..., "--by", help="the model that judged, for example sonnet"),
    apply: bool = typer.Option(False, "--apply", help="carry it out (default: a dry run)"),
    check: str | None = typer.Option(None, "--check", help="the word from the preview"),
    refuse: bool = typer.Option(
        False, "--refuse", help="set the answer aside: the notes come in another batch"
    ),
    everything: bool = typer.Option(
        False, "--all", help="in the place of ANSWER: every batch that has one, together"
    ),
    project: str | None = typer.Option(
        None, "--project", help="with --all: only the batches of this project alone"
    ),
    reader: str | None = typer.Option(
        None, "--for", help="with --all: whose batches, claude (default) or codex"
    ),
) -> None:
    """Show what the verdicts on a batch would do, and with --apply --check WORD do it.

    keep closes the row; noise, wrong and old archive the note; dup folds it into its copy;
    confirm leaves it to you (`kb review list --show confirm`). No verdict confirms a note, and
    `kb review undo-auto --batch CODE` takes the whole batch back. A second --apply after a cut
    goes on where the first one stopped. If you do not want what a dry run shows, --refuse sets
    the answer aside; else `kb review batch` offers it again on another day. --all does each of
    these things with every batch that has an answer, after one dry run with one word.
    """
    try:
        if apply and refuse:
            raise InvalidOperation("say --apply or --refuse, one of the two")
        if everything == (source is not None):
            raise InvalidOperation("say the code of a batch, or --all")
        by, folder = review_answer.judge(by), batch_files.folder()
        if everything:
            go = batch_all_cmds.Go(folder, by, project, batch_files.reader(reader))
            if refuse:
                go.refuse()
            elif apply:
                go.carry_out(check)
            else:
                go.preview()
            return
        if project or reader:
            raise InvalidOperation("--project and --for go with --all")
        code, second = _batch_of(folder, source)
        if refuse:
            if second is not None:
                raise InvalidOperation(f"batch {code} has another answer: say --refuse {code}")
            batch_files.set_aside(folder, code)
            typer.echo(f"batch {code} is set aside, its open notes come in another after a day")
            return
        todo = _plan(folder, code, by, second)
        if not apply:
            _preview(folder, todo, None if second is None else source)
            return
        if check != todo.check:
            raise InvalidOperation(review_verdicts.CHECK_FIRST)
        if second is not None:  # the owner chose it: after a cut the rest must not take the other
            batch_files.write_private(batch_files.paths(folder, code)[1], second)
        # Before the first change, so that it is on the screen if the run is cut off.
        typer.echo(f"take this batch back with: {review_batch_report.undo(code)}")
        raced = review_verdicts.apply(todo)
    except KBError as e:
        fail(e)
    batch_files.clear(folder, code)
    typer.echo(review_batch_report.result(code, raced))


def _preview(folder: Path, todo: review_verdicts.Plan, second: str | None) -> None:
    """The dry run of one answer. ``second`` names the file of one that does not lie in the
    folder, because another answer does."""
    typer.echo(review_batch_report.preview(todo))
    batch_all_cmds.show_worth_a_yes([todo], batch_files.reader())
    if second is not None:
        first = batch_files.paths(folder, todo.code)[1]
        typer.echo(f"This is a second answer. The first one stays: {first}")
    named = todo.code if second is None else shlex.quote(second)
    typer.echo(
        f"carry it out with: kb review verdicts {named} --by {todo.by} --apply --check {todo.check}"
    )


def _batch_of(folder: Path, source: str) -> tuple[str, str | None]:
    """The code of the batch, and the text of a second answer. An answer from elsewhere is kept
    in the folder, so that the code is enough from then on. If another one lies there already,
    that one stays: who looks at a second opinion has not decided against the first."""
    reader = batch_files.reader()
    if _CODE.fullmatch(source):
        review_answer.rows_of(source, reader)  # refuses one that takes no answer any more
        return source, None
    try:
        text = sys.stdin.read() if source == "-" else Path(source).expanduser().read_text("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise InvalidOperation(f"the answer cannot be read: {e}") from e
    code = review_answer.code_of(text)
    review_answer.rows_of(code, reader)
    asked, answer, _refused = batch_files.paths(folder, code)
    if asked.is_file() and text == asked.read_text("utf-8"):  # an answer may be there already
        raise InvalidOperation(
            f"that is the text of batch {code}. Its answer belongs into {answer}"
        )
    if batch_files.answer_if_any(folder, code) not in (None, text):
        return code, text
    batch_files.write_private(answer, text)
    return code, None


def _plan(folder: Path, code: str, by: str, second: str | None) -> review_verdicts.Plan:
    """What the answer in the folder would do, or the ``second`` one from elsewhere."""
    text = second
    if text is None:
        text = batch_files.answer_of(folder, code)
    try:
        return review_verdicts.plan(review_answer.check(text, code), by)
    except review_answer.AboutPairs:
        raise
    except InvalidOperation:
        if second is None:
            batch_files.set_aside(folder, code)
        raise


def review_batches_cmd() -> None:
    """Every batch: who judged it, what it did and freed, and the known answers."""
    try:
        typer.echo("\n".join([review_batch_report.table(), *review_pairs_report.table()]))
    except KBError as e:
        fail(e)
