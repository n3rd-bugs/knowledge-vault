"""kbcli.admin_cmds — the commands that look after the installation itself.

Registered in :mod:`kbcli.main`.
"""

from __future__ import annotations

import typer

from kbcli import seeds
from kbcore import migrate as migrate_mod
from kbcore import reembed as reembed_mod


def consolidate_now() -> None:
    """Request an on-demand consolidation run (the host worker executes it)."""
    from kbcore import jobs

    req_id, created = jobs.request_consolidation("cli")
    typer.echo(
        f"queued consolidation request {req_id}"
        if created
        else f"a run is already in progress (request {req_id})"
    )
    st = jobs.latest_consolidation_status()
    if st:
        typer.echo(f"status: {st['status']}")


def consolidate_status() -> None:
    """Show the latest on-demand consolidation request's status."""
    from kbcore import jobs

    st = jobs.latest_consolidation_status()
    if not st:
        typer.echo("no runs recorded yet")
        return
    typer.echo(f"#{st['id']} ({st['requested_by']}): {st['status']}")
    if st.get("result"):
        typer.echo(f"result: {st['result']}")


def seed() -> None:
    """Ingest the seed corpus (idempotent — safe to re-run)."""
    new, skipped = seeds.run_seed()
    typer.echo(f"seed: {new} new items, {skipped} duplicates skipped")


def reembed() -> None:
    """Re-embed chunks whose embed_model differs from KB_EMBED_MODEL (DATA-3)."""
    n = reembed_mod.reembed()
    typer.echo(f"re-embedded {n} chunks")


def migrate() -> None:
    """Apply pending database migrations."""
    migrate_mod.migrate()


def version() -> None:
    """Print the Knowledge Vault version."""
    typer.echo("knowledge-vault 0.1.0")
