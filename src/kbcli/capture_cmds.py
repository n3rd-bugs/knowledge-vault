"""kbcli.capture_cmds — the commands that read sessions and repositories into the KB.

Registered in :mod:`kbcli.main`. The extraction code is imported when a command runs, so that
the others start fast.
"""

from __future__ import annotations

import typer

from kbcli.common import fail
from kbcore.errors import KBError


def ingest_session_cmd(
    path: str = typer.Argument(..., help="path to the Claude Code .jsonl transcript"),
    project: str = typer.Option(..., "--project", "-p"),
    repo: str | None = typer.Option(None, "--repo", help="git worktree root (for code_ref)"),
    branch: str | None = typer.Option(None, "--branch"),
    commit: str | None = typer.Option(None, "--commit", help="short commit for code_ref"),
    queue: bool = typer.Option(
        False,
        "--queue",
        help="enqueue the delta for the nightly drain (GPU-free) instead of extracting now",
    ),
) -> None:
    """Extract unverified knowledge from a session transcript (§7.2, opt-in)."""
    from kbworker.sessions import ingest_session

    try:
        summary = ingest_session(
            path, project, repo=repo, branch=branch, commit=commit, queue=queue
        )
    except KBError as e:
        fail(e)
    verb = "queued" if queue else "saved (unverified)"
    typer.echo(
        f"session {summary.path}: {summary.saved} {verb}, "
        f"{summary.rejected} rejected, offset {summary.offset}"
    )


def ingest_repo_cmd(
    path: str = typer.Argument(..., help="path to a git repository"),
) -> None:
    """Ingest git-tracked docs from a repo — never source files (§7.5, Invariant 9)."""
    from kbworker.reposcan import scan_repo

    try:
        summary = scan_repo(path)
    except (KBError, ValueError) as e:
        fail(e)
    typer.echo(
        f"repo {summary.repo} (project={summary.project}, commit={summary.commit or '-'}): "
        f"{summary.saved} docs ingested, {summary.skipped_dupes} duplicates skipped"
    )
    for uri in summary.ingested:
        typer.echo(f"  + {uri}")


def reprocess_cmd(
    project: str | None = typer.Option(None, "--project", "-p", help="only this project"),
    before: str | None = typer.Option(
        None, "--before", help="only sources ingested before this ISO date/timestamp"
    ),
    extractor: str | None = typer.Option(
        None, "--extractor", help="only items extracted by this model (meta.extractor)"
    ),
    limit: int | None = typer.Option(None, "--limit", help="cap the number of raws replayed"),
    apply: bool = typer.Option(
        False, "--apply", help="perform writes (default: shadow/dry-run, writes nothing)"
    ),
) -> None:
    """Re-run the CURRENT extraction pipeline over retained session raws.

    Invariant 8: this invokes the 14B extractor stack — a sanctioned,
    owner-invoked path exactly like `kb ingest-session`. It NEVER supersedes or
    deletes: improved/new extractions land as NEW unverified items with review
    rows (the existing trust flow) and identical re-extractions dedupe to
    no-ops; prior items stay untouched. Default is shadow (dry-run): it reports
    what WOULD change and writes nothing — opt into writes with --apply.
    """
    from kbcore import reprocess as reprocess_mod

    try:
        summary = reprocess_mod.reprocess(
            project=project, before=before, extractor=extractor, limit=limit, shadow=not apply
        )
    except KBError as e:
        fail(e)
    mode = "apply" if apply else "shadow"
    typer.echo(
        f"reprocess ({mode}): {summary['sources_seen']} source(s) seen, "
        f"{summary['errors']} error(s)"
    )
    if apply:
        typer.echo(
            f"  saved {summary['saved']} new unverified item(s) (review-queued); "
            f"{summary['rejected']} rejected"
        )
    else:
        typer.echo(
            f"  would save {summary['would_save']} new item(s); "
            f"{summary['dedup']} dedup no-op(s); {summary['rejected']} rejected"
        )
        typer.echo("  shadow run — nothing written; re-run with --apply to write")
