"""kbcli.write_cmds — the commands that save, correct, archive and link items.

Registered in :mod:`kbcli.main`. Thin shells over kbcore, as every command here.
"""

from __future__ import annotations

import json
import sys

import typer

from kbcli.common import fail
from kbcore import browse, graph, items
from kbcore import ingest as ingest_mod
from kbcore import supersede as supersede_mod
from kbcore.errors import KBError

TAGS_HELP = "Namespaced tags, repeatable: lang:c hw:tps55288 protocol:spi tool:systemd …"


def _read_body(body: str | None, file: typer.FileText | None) -> str:
    if body is not None:
        return body
    if file is not None:
        return file.read()
    if not sys.stdin.isatty():
        return sys.stdin.read()
    fail(KBError("provide a body via --body, --file, or stdin"))


def _parse_code_ref(code_ref: str | None) -> dict | None:
    if not code_ref:
        return None
    try:
        return json.loads(code_ref)
    except json.JSONDecodeError as e:
        fail(
            KBError(
                f'--code-ref must be JSON like {{"repo":"x","path":"src/a.c","lines":"1-9"}}: {e}'
            )
        )


def add(
    project: str = typer.Option(..., "--project", "-p"),
    type: str = typer.Option("note", "--type", "-t"),
    title: str = typer.Option(..., "--title"),
    body: str | None = typer.Option(None, "--body"),
    file: typer.FileText | None = typer.Option(None, "--file"),
    tags: list[str] = typer.Option([], "--tag", help=TAGS_HELP),
    code_ref: str | None = typer.Option(None, "--code-ref", help="JSON code anchor"),
    valid_from: str | None = typer.Option(
        None, "--valid-from", help="ISO date/timestamp the fact became true (valid-time)"
    ),
    valid_to: str | None = typer.Option(
        None, "--valid-to", help="ISO date/timestamp the fact stopped being true (exclusive)"
    ),
) -> None:
    """Save a verified item (manual knowledge entry)."""
    try:
        item_id = ingest_mod.ingest(
            project,
            type,
            title,
            _read_body(body, file),
            kind="manual",
            tags=list(tags),
            code_ref=_parse_code_ref(code_ref),
            valid_from=items.parse_instant(valid_from, "valid_from") if valid_from else None,
            valid_to=items.parse_instant(valid_to, "valid_to") if valid_to else None,
        )
    except (KBError, ValueError) as e:
        fail(e)
    if item_id is None:
        typer.echo("duplicate content — nothing ingested")
    else:
        typer.echo(f"saved item {item_id}")


def adr(
    project: str = typer.Option(..., "--project", "-p"),
    title: str = typer.Option(..., "--title"),
    context: str = typer.Option("", "--context"),
    decision: str = typer.Option("", "--decision"),
    alternatives: str = typer.Option("", "--alternatives"),
    consequences: str = typer.Option("", "--consequences"),
    tags: list[str] = typer.Option([], "--tag", help=TAGS_HELP),
    code_ref: str | None = typer.Option(None, "--code-ref"),
) -> None:
    """Save a decision with the soft ADR template (PRAG-4 — sections may stay empty)."""
    body = (
        f"## Context\n{context}\n\n## Decision\n{decision}\n\n"
        f"## Alternatives\n{alternatives}\n\n## Consequences\n{consequences}"
    )
    try:
        item_id = ingest_mod.ingest(
            project,
            "decision",
            title,
            body,
            kind="manual",
            tags=list(tags),
            code_ref=_parse_code_ref(code_ref),
        )
    except (KBError, ValueError) as e:
        fail(e)
    typer.echo(
        "duplicate content — nothing ingested" if item_id is None else f"saved decision {item_id}"
    )


def supersede_cmd(
    old_id: int = typer.Argument(...),
    reason: str = typer.Option(..., "--reason"),
    new_body: str | None = typer.Option(None, "--body"),
    new_item_id: int | None = typer.Option(None, "--new-item"),
    title: str | None = typer.Option(None, "--title", help="New title (--body path)"),
    valid_from: str | None = typer.Option(
        None, "--valid-from", help="Override the replacement's valid-time start (--body path)"
    ),
    valid_to: str | None = typer.Option(
        None, "--valid-to", help="Override the replacement's valid-time end (exclusive)"
    ),
) -> None:
    """Replace an item without losing history (corrections go here, never edits)."""
    try:
        new_id = supersede_mod.supersede(
            old_id,
            new_item_id=new_item_id,
            new_body=new_body,
            title=title,
            reason=reason,
            valid_from=items.parse_instant(valid_from, "valid_from") if valid_from else None,
            valid_to=items.parse_instant(valid_to, "valid_to") if valid_to else None,
        )
    except (KBError, ValueError) as e:
        fail(e)
    typer.echo(browse.touched(f"item {old_id} superseded by {new_id}", old_id, new_id))


def archive_cmd(
    item_ids: list[int] = typer.Argument(..., help="item id(s) to archive"),
    reason: str = typer.Option("", "--reason", help="why (recorded in meta for audit)"),
    undo: bool = typer.Option(False, "--undo", help="bring archived item(s) back"),
) -> None:
    """Owner maintenance: archive item(s), or bring them back with --undo. Nothing is deleted."""
    if undo:
        _unarchive(item_ids)
        return
    if not reason:
        fail(KBError("say why with --reason (or --undo to bring item(s) back)"))
    archived = skipped = 0
    for item_id in item_ids:
        try:
            if items.archive_item(item_id, reason=reason):
                typer.echo(f"item {item_id} archived")
                archived += 1
            else:
                typer.echo(f"item {item_id} already non-active — skipped")
                skipped += 1
        except KBError as e:
            typer.echo(f"item {item_id}: {e}")
    typer.echo(f"archive: {archived} archived, {skipped} skipped, {len(item_ids)} requested")


def _unarchive(item_ids: list[int]) -> None:
    back = 0
    for item_id in item_ids:
        try:
            done = items.unarchive_item(item_id)
        except KBError as e:
            typer.echo(f"item {item_id}: {e}")
            continue
        typer.echo(f"item {item_id} {'is back' if done else 'is not archived - skipped'}")
        back += done
    typer.echo(f"archive --undo: {back} of {len(item_ids)} brought back")


def link_cmd(
    src: int = typer.Argument(..., help="source item id"),
    rel: str = typer.Argument(..., help="fixes | alternative_to | depends_on | …"),
    dst: int = typer.Argument(..., help="destination item id"),
    evidence: int | None = typer.Option(None, "--evidence", help="evidence item id"),
) -> None:
    """Relate two items, e.g. `kb link 12 fixes 7`."""
    try:
        graph.link(src, rel, dst, evidence_item=evidence)
    except KBError as e:
        fail(e)
    typer.echo(browse.touched(f"linked {src} -{rel}-> {dst}", src, dst))
