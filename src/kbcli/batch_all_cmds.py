"""kbcli.batch_all_cmds — the triage in one go: the ``--all`` of `kb review batch` and `verdicts`
(§7.4, :mod:`kbcore.review_batch_all`)."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any, NamedTuple

import typer

from kbcli import batch_files
from kbcore import review_batch, review_batch_all, review_batch_report, review_verdicts
from kbcore.errors import InvalidOperation


def hand_out(folder: Path, project: str | None, reader: str) -> None:
    """Every batch that was left, then new ones until no note waits that a session was shown."""
    to_judge = judged = 0
    mine = review_batch.unfinished(reader, young=True, project=project)
    for code, worth_reading in review_batch.unfinished(reader, young=True).items():
        text, _answer, refused = batch_files.paths(folder, code)
        ready = batch_files.answer_if_any(folder, code) is not None
        if not ready and not (worth_reading and text.is_file() and not refused.is_file()):
            continue
        # First of all, and for other projects too: else its notes are drawn again after a day.
        batch_files.renew(folder, code)
        if code not in mine:
            continue
        if ready:
            typer.echo(f"batch {code}: it is judged")
            judged += 1
        else:
            typer.echo(f"batch {code}: it was not finished, go on with it")
            batch_files.show(folder, code, reader)
            to_judge += 1
    new = took = places = 0
    for batch in review_batch_all.draw(reader, project, left=to_judge):
        batch_files.write_private(folder / f"{batch.code}.txt", batch.text)
        typer.echo(f"batch {batch.code}: {batch.rows} notes")
        batch_files.show(folder, batch.code, reader)
        new, took, places = new + 1, took + batch.shown, batch.places
    if not judged + to_judge + new:
        typer.echo(review_batch_report.nothing(project, reader, shown_only=True))
        return
    said = f"{to_judge + new} batches to judge, {judged} judged already."
    if new:
        share = f" ({took / places:.0%})" if places else ""
        said += (
            f" The new ones took {took} of the {places} places that notes had in results and "
            f"prompts in the last 30 days{share}"
        )
    typer.echo(said)
    if to_judge + new >= review_batch_all.MOST:
        typer.echo("That is the most for one go. The other notes wait for the next time.")
    typer.echo(f"then: {_command('MODEL', project, reader)}")


def _command(by: str, project: str | None, reader: str) -> str:
    only = f" --project {shlex.quote(project)}" if project else ""
    whose = f" --for {reader}" if reader != review_batch.CLAUDE else ""
    return f"kb review verdicts --all{only}{whose} --by {by}"


def show_worth_a_yes(plans: list[review_verdicts.Plan], reader: str) -> None:
    """The proposals with their texts, for a session that checks them. Not for Codex: its main
    session has a shell and reads no note (contrib/codex/kb-triage)."""
    if reader == review_batch.CLAUDE and (said := review_batch_report.worth_a_yes(*plans)):
        typer.echo(said)


class Go(NamedTuple):
    """The answers of one go: all batches of a reader, or those of one project alone."""

    folder: Path
    by: str
    project: str | None
    reader: str

    def preview(self) -> None:
        answers, silent = self._answers()
        todo = self._plan(answers)
        said = {plan.code: plan.check for plan in todo.plans}
        shown = {**self._kind(), "check": todo.check, "answers": said}
        batch_files.write_private(self.folder / batch_files.SHOWN, json.dumps(shown))
        if silent:
            typer.echo(f"left out, because they have no answer yet: {' '.join(silent)}")
        typer.echo(review_batch_report.preview(*todo.plans))
        show_worth_a_yes(todo.plans, self.reader)
        command = _command(self.by, self.project, self.reader)
        typer.echo(f"carry it out with: {command} --apply --check {todo.check}")

    def refuse(self) -> None:
        """The owner said no to what the last preview showed, not to an answer that came later."""
        shown = self._shown()
        codes = [code for code in self._answers()[0] if code in shown["answers"]]
        if not codes:
            raise InvalidOperation(review_verdicts.CHECK_FIRST)
        for code in codes:
            batch_files.set_aside(self.folder, code)
        (self.folder / batch_files.SHOWN).unlink(missing_ok=True)
        typer.echo(f"set aside: {' '.join(codes)}. Their open notes come in others after a day")

    def carry_out(self, check: str | None) -> None:
        """Do what the preview with this word showed, and nothing that came later. After a cut
        the same word goes on where it stopped."""
        shown = self._shown()
        if check != shown["check"]:
            raise InvalidOperation(review_verdicts.CHECK_FIRST)
        agreed: dict[str, str] = shown["answers"]
        plans = self._rest(agreed)
        # Before the first change, so that it is on the screen if the run is cut off.
        typer.echo(f"take one back with {review_batch_report.undo('CODE')}: {' '.join(agreed)}")
        raced = 0
        for plan in plans:
            raced += review_verdicts.apply(plan)
            batch_files.clear(self.folder, plan.code)
        typer.echo(review_batch_report.results(agreed, raced))
        # Last of all: until the owner has seen the figures, the same word asks for them again.
        (self.folder / batch_files.SHOWN).unlink(missing_ok=True)

    def _kind(self) -> dict[str, str | None]:
        """What the command that follows a preview has to say again."""
        return {"by": self.by, "project": self.project, "reader": self.reader}

    def _shown(self) -> dict[str, Any]:
        """What the last preview showed: its word, and the check word of each answer. It must
        have been one of the same kind: a session may look at another project in between."""
        try:
            shown = json.loads((self.folder / batch_files.SHOWN).read_text("utf-8"))
        except (OSError, ValueError):
            shown = {}
        if self._kind().items() <= shown.items():
            return shown
        raise InvalidOperation(review_verdicts.CHECK_FIRST)

    def _rest(self, agreed: dict[str, str]) -> list[review_verdicts.Plan]:
        """The plans of the batches that are not finished yet. None of the answers may have
        changed since the preview, and none of the batches be gone: they last for a week."""
        left = review_batch.unfinished(self.reader, young=True)
        texts = {code: batch_files.answer_of(self.folder, code) for code in agreed if code in left}
        if gone := agreed.keys() - texts.keys() - review_batch.carried_out(agreed):
            raise InvalidOperation(
                f"nothing is changed: {' '.join(sorted(gone))} can no longer be carried out "
                "(more than a week old, or taken back). Look at a new preview."
            )
        plans = review_batch_all.plan(texts, self.by, self.reader).plans
        if {plan.code: plan.check for plan in plans} != {code: agreed[code] for code in texts}:
            raise InvalidOperation(review_verdicts.CHECK_FIRST)
        return plans

    def _plan(self, answers: dict[str, str]) -> review_batch_all.Together:
        """What they would do. An answer that is refused is set aside, and the others go on."""
        todo = review_batch_all.plan(answers, self.by, self.reader)
        for code, why in todo.refused.items():
            batch_files.set_aside(self.folder, code)
            typer.echo(f"batch {code} is left out: {why}")
        if not todo.plans:
            raise InvalidOperation("no answer is left")
        return todo

    def _answers(self) -> tuple[dict[str, str], list[str]]:
        """The answers that nobody carried out yet, by the code of their batch in the order in
        which the batches were handed out, and the codes of those that still wait for one."""
        answers, silent = {}, []
        for code in review_batch.unfinished(self.reader, young=True, project=self.project):
            text, _answer, refused = batch_files.paths(self.folder, code)
            if said := batch_files.answer_if_any(self.folder, code):
                answers[code] = said
            elif text.is_file() and not refused.is_file():
                silent.append(code)
        if not answers:
            raise InvalidOperation("no batch has an answer yet (kb review batch --all)")
        return answers, silent
