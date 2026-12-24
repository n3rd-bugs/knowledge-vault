"""kbcli.graph_cmds — Phase 5 CLI commands: trace, similar, stats, tools, backfill-entities.

Registered as top-level `kb` commands from kbcli.main. Thin shells over kbcore.
"""

from __future__ import annotations

import asyncio

import typer

from kbcore import entities, graph, render, stats, tool_calls
from kbcore.errors import KBError


def _fail(err: Exception) -> None:
    typer.secho(f"error: {err}", fg="red", err=True)
    raise typer.Exit(code=1)


def stats_cmd() -> None:
    """Corpus stats: counts by type/project/trust/status, entities, relations."""
    typer.echo(render.render_stats(stats.stats()))


def tools_cmd(
    days: int = typer.Option(30, "--days", min=1, help="how far back, today included"),
) -> None:
    """How often each MCP tool was called, how often it failed, and which ones nobody used.

    web.status and cli.status are looks at the page /status and at `kb status`.
    save_request:PROJECT says how often a session of PROJECT was asked to save after a compaction.
    """
    from kbmcp.server import mcp  # the only place that knows all of them; slow to load

    used = tool_calls.usage(days)
    for tool in used:
        failed = f", {tool.errors} failed" if tool.errors else ""
        typer.echo(f"{tool.calls:>7}  {tool.tool}  (last {tool.last}{failed})")
    known = {tool.name for tool in asyncio.run(mcp.list_tools())}
    if unused := sorted(known - {tool.tool for tool in used}):
        typer.echo(f"not once in {days} days: {', '.join(unused)}")


def trace_cmd(
    node_id: int = typer.Argument(..., help="item (or entity) id to trace from"),
    node_kind: str = typer.Option("item", "--kind", help="item | entity"),
    depth: int = typer.Option(2, "--depth"),
) -> None:
    """Trace the relation graph (supersession, fixes, derived_from, mentions)."""
    try:
        tree = graph.trace(node_kind, node_id, depth=depth)
    except KBError as e:
        _fail(e)
    typer.echo(render.render_trace(tree))


def similar_cmd(
    item_id: int = typer.Argument(...),
    k: int = typer.Option(5, "-k"),
) -> None:
    """Nearest active items by meaning — "have we hit this before?"."""
    try:
        hits = graph.similar(item_id, k=k)
    except KBError as e:
        _fail(e)
    typer.echo(render.render_similar(hits))


def backfill_cmd() -> None:
    """Populate entities/mentions for existing items from their tags + code_ref."""
    processed = entities.backfill_entities()
    typer.echo(f"backfill-entities: processed {processed} active items")
