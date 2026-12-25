"""kbcli.main — the `kb` command-line entrypoint (PLAN.md §11 Phase 1).

Thin shell over kbcore: parse args, call the service function, render. All
writes happen inside kbcore transactions; domain errors become clean exit
messages (CLAUDE.md §Code style).
"""

from __future__ import annotations

import typer

from kbcli import (
    admin_cmds,
    answers_cmd,
    bench_cmds,
    capture_cmds,
    deepsearch_cmd,
    eval_cmds,
    graph_cmds,
    group_cmds,
    help_cmds,
    hooks_cmds,
    lasting_cmds,
    principal_cmds,
    queue_cmds,
    render,
    repair_cmds,
    review_cmds,
    said_cmds,
    scrub_audit_cmd,
    status_cmd,
    write_cmds,
)
from kbcli.common import fail
from kbcore import item_filters, items, search, search_text_only
from kbcore.errors import KBError

app = typer.Typer(help="Knowledge Vault CLI", no_args_is_help=True)
project_app = typer.Typer(help="Project registry commands")
app.add_typer(project_app, name="project")
project_app.add_typer(group_cmds.group_app, name="group")
app.add_typer(review_cmds.review_app, name="review")
app.add_typer(principal_cmds.principal_app, name="principal")
app.add_typer(eval_cmds.eval_app, name="eval")
eval_cmds.eval_app.command("help-draw")(help_cmds.help_draw_cmd)
eval_cmds.eval_app.command("help-score")(help_cmds.help_score_cmd)
app.add_typer(repair_cmds.repair_app, name="repair")
app.add_typer(bench_cmds.bench_app, name="bench")
app.add_typer(queue_cmds.queue_app, name="queue")
app.add_typer(hooks_cmds.hooks_app, name="hooks")
app.add_typer(said_cmds.said_app, name="said")
app.add_typer(lasting_cmds.lasting_app, name="lasting")
# The commands without a group. Those of this file follow below.
app.command("add")(write_cmds.add)
app.command("adr")(write_cmds.adr)
app.command("supersede")(write_cmds.supersede_cmd)
app.command("archive")(write_cmds.archive_cmd)
app.command("link")(write_cmds.link_cmd)
app.command("stats")(graph_cmds.stats_cmd)
app.command("tools")(graph_cmds.tools_cmd)
app.command("status")(status_cmd.status_cmd)
app.command("deep-search")(deepsearch_cmd.deep_search_cmd)
app.command("trace")(graph_cmds.trace_cmd)
app.command("similar")(graph_cmds.similar_cmd)
app.command("ingest-session")(capture_cmds.ingest_session_cmd)
app.command("ingest-repo")(capture_cmds.ingest_repo_cmd)
app.command("reprocess")(capture_cmds.reprocess_cmd)
app.command("consolidate-now")(admin_cmds.consolidate_now)
app.command("consolidate-status")(admin_cmds.consolidate_status)
app.command("scrub-audit")(scrub_audit_cmd.scrub_audit_cmd)
app.command("answers")(answers_cmd.answers_cmd)
app.command("backfill-entities")(graph_cmds.backfill_cmd)
app.command("seed")(admin_cmds.seed)
app.command("reembed")(admin_cmds.reembed)
app.command("migrate")(admin_cmds.migrate)
app.command("version")(admin_cmds.version)


@app.command("search")
def search_cmd(
    query: str = typer.Argument(...),
    project: str | None = typer.Option(None, "--project", "-p"),
    domain: str | None = typer.Option(None, "--domain"),
    type: str | None = typer.Option(None, "--type", "-t"),
    tags: list[str] = typer.Option([], "--tags", help="Filter: item must carry all given tags"),
    boost_project: str | None = typer.Option(None, "--boost-project"),
    include_superseded: bool = typer.Option(False, "--include-superseded"),
    include_archived: bool = typer.Option(False, "--include-archived"),
    as_of: str | None = typer.Option(
        None, "--as-of", help="Valid-time filter: only facts true at this ISO date/timestamp"
    ),
    k: int = typer.Option(8, "-k"),
    in_talk: bool = typer.Option(
        False, "--said", help="Search the words of past conversations; only --project counts then"
    ),
) -> None:
    """Hybrid search across all projects (default) — cross-domain recall is the point."""
    if in_talk:
        return said_cmds.search_said(query, project)
    try:
        hits = search.search(
            query,
            project=project,
            domain=domain,
            type=type,
            tags=list(tags) or None,
            boost_project=boost_project,
            include_superseded=include_superseded,
            include_archived=include_archived,
            as_of=items.parse_instant(as_of, "as_of") if as_of else None,
            k=k,
            tool="cli.search",
        )
    except KBError as e:
        fail(e)
    if note := search_text_only.note(hits):
        typer.echo(note)
    if not hits:
        typer.echo(
            item_filters.no_match(
                type=type, project=project, domain=domain, tags=list(tags), as_of=as_of
            )
        )
        return
    for i, hit in enumerate(hits, 1):
        typer.echo(render.render_hit(hit, i))
        typer.echo("")


@app.command()
def get(
    item_id: int = typer.Argument(...),
    with_relations: bool = typer.Option(True, "--with-relations/--no-relations"),
) -> None:
    """Show one item in full: body, links, supersession chain."""
    try:
        item = items.get_item(item_id, with_relations=with_relations)
    except KBError as e:
        fail(e)
    typer.echo(render.render_item(item))


@app.command()
def projects() -> None:
    """Project registry: name, domain, item counts, last activity."""
    typer.echo(render.render_projects(items.list_projects()))


@project_app.command("set")
def project_set(
    name: str = typer.Argument(...),
    domain: str | None = typer.Option(None, "--domain"),
    repos: list[str] = typer.Option([], "--repo", help="repeatable local repo path"),
    description: str | None = typer.Option(None, "--description"),
    public: bool | None = typer.Option(None, "--public/--private", help="allow-list flag"),
) -> None:
    """Create/update registry metadata (DATA-8); --public/--private flips the allow-list flag."""
    items.set_project(
        name, domain=domain, repos=list(repos) or None, description=description, public=public
    )
    vis = "" if public is None else f" ({'public' if public else 'private'})"
    typer.echo(f"project {name} updated{vis}")


if __name__ == "__main__":
    app()
