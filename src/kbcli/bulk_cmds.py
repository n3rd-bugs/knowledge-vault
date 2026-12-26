"""kbcli.bulk_cmds — `kb review bulk` and `kb review apply-triage`, the batch paths.

Moved out of :mod:`kbcli.review_cmds` (that file sits against the 300-line
ratchet — the promote_cmds/expire_cmds seam) when the ``--suggested-rejects``
mode landed (review #5 strat-8): the pending reject backlog (2,153 rows with no
action surface) gets an owner-speed path that DEFAULTS TO A DRY RUN, prints
exactly what it would archive, and asks for confirmation before writing — the
promote_cmds pattern. The legacy selector mode (``--action`` + ``--ids`` /
``--project``) is byte-identical to what review_cmds shipped: it writes
immediately, as existing scripts rely on. Thin shell over kbcore (Invariant 2):
:mod:`kbcore.review_bulk_rejects` selects, keeps one copy of every duplicate and
stamps each change, so that ``kb review undo-auto --batch`` can take the run back.
``--program-text`` works the same way (:mod:`kbcore.review_program_text`), but shows
every note in full, because no model and no reviewer has judged it.
"""

from __future__ import annotations

import typer

from kbcli.repair_shared import _locked_apply
from kbcore import review_auto, review_bulk_rejects, review_program_text, review_triage
from kbcore.errors import KBError
from kbcore.render import one_line

#: Rows shown in full in the dry-run/apply preview; the rest are summarized.
PREVIEW_ROWS = 20
#: So much of a note is shown by --program-text. Only one named by hand can be longer.
NOTE_CHARS = 400


def _fail(err: Exception) -> None:
    typer.secho(f"error: {err}", fg="red", err=True)
    raise typer.Exit(code=1)


def review_bulk(
    action: str | None = typer.Option(None, "--action", help="promote | reject | dismiss"),
    ids: str = typer.Option("", "--ids", help='comma-separated queue ids, e.g. "1,2,3"'),
    project: str | None = typer.Option(
        None,
        "--project",
        help="every open row of this project (asks first); with --ids: only those of them",
    ),
    suggested_rejects: bool = typer.Option(
        False,
        "--suggested-rejects",
        help="archive the items the LLM triage suggested rejecting (dry run by default)",
    ),
    limit: int = typer.Option(
        0, "--limit", help="bound the --suggested-rejects selection (0 = all)"
    ),
    program_text: bool = typer.Option(
        False,
        "--program-text",
        help="archive the notes that only repeat Claude Code's own sentences (dry run by default)",
    ),
    items: str = typer.Option(
        "", "--items", help='--program-text only: archive these items too, e.g. "1,2,3"'
    ),
    apply: bool = typer.Option(
        False, "--apply", help="--suggested-rejects, --program-text: write after confirming"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="--suggested-rejects, --program-text: a dry run (the default)"
    ),
) -> None:
    """Batch-drain open review rows (owner tool).

    Three modes. ``--action`` + ``--ids`` applies one action immediately, and
    ``--action`` + ``--project`` to every open row of the project after a question: neither
    has a way back. ``--suggested-rejects`` selects the
    open rows whose stored triage verdict is reject_*: noise is archived, a
    duplicate is folded into the copy that stays, and one copy always stays.
    ``--program-text`` selects the unverified notes that only repeat how Claude Code wants
    foreign text to be treated, and archives them. These two are a dry run unless
    ``--apply``, which asks first; ``kb review undo-auto --batch`` takes a run back.
    """
    if program_text:
        if action is not None or ids or suggested_rejects or limit:
            _fail(
                KBError(
                    "--program-text picks its own notes; drop --action/--ids/--suggested-rejects/"
                    "--limit"
                )
            )
        _program_text(project, items, write=apply and not dry_run)
        return
    if items:
        _fail(KBError("--items applies to --program-text only"))
    if suggested_rejects:
        if action is not None or ids:
            _fail(KBError("--suggested-rejects picks its own rows; drop --action/--ids"))
        _suggested_rejects(project, limit, write=apply and not dry_run)
        return
    if apply or dry_run:
        _fail(KBError("--apply/--dry-run apply to --suggested-rejects and --program-text only"))
    if action is None:
        _fail(
            KBError("pass --action promote|reject|dismiss, --suggested-rejects or --program-text")
        )
    try:
        queue_ids = [int(x) for x in ids.split(",") if x.strip()] or None
    except ValueError:
        _fail(KBError(f"--ids must be comma-separated integers, got {ids!r}"))
    if project and not queue_ids:
        typer.confirm(f"{action} every open row of {project}? There is no undo", abort=True)
    try:
        results = review_auto.bulk_resolve(action, queue_ids=queue_ids, project=project)
    except KBError as e:
        _fail(e)
    for qid, outcome in results:
        typer.echo(f"[{qid}] {outcome}")
    errs = sum(1 for _, o in results if o.startswith("error"))
    typer.echo(
        f"bulk {action}: {len(results) - errs} resolved, {errs} error(s), {len(results)} row(s)"
    )


def _suggested_rejects(project: str | None, limit: int, *, write: bool) -> None:
    """Preview (always) then optionally apply the pending reject suggestions."""
    try:
        todo = review_bulk_rejects.plan(project=project, limit=limit or None)
    except KBError as e:
        _fail(e)
    if not (todo.retire or todo.winners or todo.left_open):
        typer.echo("no pending reject suggestions")
        return
    for r in todo.retire[:PREVIEW_ROWS]:
        proj, title = todo.titles[r.qid]
        fold = f" (item {r.dup_of} stays)" if r.action == "reject_duplicate" else ""
        read = " [read in the last 30 days]" if r.accessed else ""
        typer.echo(f"[{r.qid}] item {r.item_id} {proj} {r.action}{fold}{read}: {title}")
    if len(todo.retire) > PREVIEW_ROWS:
        typer.echo(f"... and {len(todo.retire) - PREVIEW_ROWS} more row(s)")
    if used := sum(1 for r in todo.retire if r.accessed):
        typer.echo(f"{used} of these were read in the last 30 days (listed first)")
    noise = sum(1 for r in todo.retire if r.action == "reject_noise")
    folds = len(todo.retire) - noise
    if todo.winners:
        typer.echo(f"{len(todo.winners)} row(s) name the copy that stays: they close, it is kept")
    for why, n in sorted(todo.left_open.items()):
        typer.echo(f"{n} row(s) stay open: {why}")
    if not write:
        typer.echo(
            f"dry run: {noise} item(s) would be archived, {folds} folded into the copy that "
            "stays - re-run with --apply to write"
        )
        return
    typer.confirm(f"archive {noise} item(s) and fold {folds} duplicate(s)?", abort=True)

    def _write() -> review_bulk_rejects.BulkResult:
        batch = review_bulk_rejects.new_batch()
        # Before the first change, so that it is on the screen if the run is cut off.
        typer.echo(f"take this run back with: kb review undo-auto --batch {batch}")
        return review_bulk_rejects.apply(todo, batch)

    # Never beside the nightly: both would claim the same rows, and the undo of one run could
    # not tell whose they were.
    done = _locked_apply(_write)
    typer.echo(
        f"bulk reject: {done.archived} archived, {done.failed} error(s), {done.folded} folded, "
        f"{done.kept} closed as the copy that stays"
    )


def _program_text(project: str | None, items: str, *, write: bool) -> None:
    """Show every note in full, then optionally archive exactly these."""
    try:
        named = [int(x) for x in items.split(",") if x.strip()]
    except ValueError:
        _fail(KBError(f"--items must be comma-separated integers, got {items!r}"))
    try:
        notes = review_program_text.listed(project, named)
    except KBError as e:
        _fail(e)
    if not notes:
        typer.echo("no note only repeats the program's own sentences")
        return
    for note in notes:
        read = " [read in the last 30 days]" if note["accessed"] else ""
        body = one_line(note["body"])
        rest = f" ... ({len(body)} characters)" if len(body) > NOTE_CHARS else ""
        typer.echo(f"item {note['item_id']} {note['project']}{read}: {one_line(note['title'])}")
        typer.echo(f"    {body[:NOTE_CHARS]}{rest}")
    if not write:
        typer.echo(
            f"dry run: {len(notes)} note(s) would be archived - re-run with --apply to write"
        )
        return
    typer.confirm(f"archive {len(notes)} note(s)?", abort=True)

    def _write() -> review_bulk_rejects.BulkResult:
        batch = review_bulk_rejects.new_batch()
        # Before the first change, so that it is on the screen if the run is cut off.
        typer.echo(f"take this run back with: kb review undo-auto --batch {batch}")
        return review_program_text.reject(notes, batch)

    done = _locked_apply(_write)  # never beside the nightly, as for --suggested-rejects
    typer.echo(f"program text: {done.archived} archived, {done.failed} error(s)")


def review_apply_triage(
    actions: str = typer.Option(
        "",
        "--actions",
        help='filter suggestion kinds, e.g. "keep,reject_noise" (default: all three)',
    ),
    project: str | None = typer.Option(None, "--project", help="only this project's rows"),
    ids: str = typer.Option("", "--ids", help='comma-separated queue ids, e.g. "1,2,3"'),
    every: bool = typer.Option(False, "--all", help="every row that has a suggestion"),
) -> None:
    """Apply stored LLM triage suggestions in bulk (the explicit human step).

    keep → row closes, item untouched; reject_noise → item archived;
    reject_duplicate → item marked duplicate of the suggested canonical. All
    status flips (Invariant 5); a row with a bad suggestion stays open. Say which
    rows: --ids applies at once, --project and --all ask first, because only
    `kb review bulk --suggested-rejects` leaves a trace that can be undone.
    """
    try:
        queue_ids = [int(x) for x in ids.split(",") if x.strip()] or None
    except ValueError:
        _fail(KBError(f"--ids must be comma-separated integers, got {ids!r}"))
    if not (queue_ids or project or every):
        _fail(KBError("say which rows: --ids, --project or --all"))
    if not queue_ids:
        where = f"project {project}" if project else "ALL projects"
        typer.confirm(f"apply every stored suggestion of {where}? There is no undo", abort=True)
    action_set = {a.strip() for a in actions.split(",") if a.strip()} or None
    try:
        results = review_triage.apply_triage(
            actions=action_set, project=project, queue_ids=queue_ids
        )
    except KBError as e:
        _fail(e)
    for qid, outcome in results:
        typer.echo(f"[{qid}] {outcome}")
    errs = sum(1 for _, o in results if o.startswith("error"))
    typer.echo(
        f"apply-triage: {len(results) - errs} applied, {errs} error(s), {len(results)} row(s)"
    )
