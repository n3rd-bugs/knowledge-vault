"""kbcli.scrub_audit_cmd — ``kb scrub-audit`` (owner, read-only).

A thin shell over :func:`kbcore.scrub_audit.audit` (Invariant 2 — no SQL here).
"""

from __future__ import annotations

import typer

from kbcore import scrub_audit
from kbcore.errors import KBError

_STORE_HELP = f"repeatable; one of {', '.join(scrub_audit.STORE_NAMES)}"


def render_report(report: scrub_audit.StoreReport, max_ids: int) -> str:
    """One store's lines — pure, so tests pin the exact text."""
    lines = [f"{report.store}: {report.rows:,} rows read"]
    for label, n in sorted(report.hits.items()):
        ids = report.ids[label]
        shown = ids if max_ids <= 0 else ids[:max_ids]
        what = "item ids" if report.store == "chunks" else "ids"
        more = f" and {len(ids) - len(shown):,} more (--ids 0)" if len(ids) > len(shown) else ""
        lines.append(
            f"  {label}: hits {n:,}, {what} {len(ids):,}: {', '.join(map(str, shown))}{more}"
        )
    return "\n".join(lines)


def scrub_audit_cmd(
    days: int | None = typer.Option(None, "--days", help="only rows of the last N days"),
    store: list[str] = typer.Option([], "--store", help=_STORE_HELP),
    ids: int = typer.Option(20, "--ids", help="ids to print per rule; 0 = all"),
) -> None:
    """Which stored rows still hold a credential that today's scrub rules know: hits and row
    ids per table and rule, never the value. Changes nothing. The queue alone takes minutes;
    --days or --store shortens it. It reads the database, not the originals under KB_RAW."""
    found = False
    try:
        for report in scrub_audit.audit(days, store):
            typer.echo(render_report(report, ids))
            found = found or bool(report.hits)
    except KBError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        raise typer.Exit(code=1) from None
    if found:
        typer.echo("\nNothing was changed. Whatever is real in this list must be replaced.")
