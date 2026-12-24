"""kbweb.views_meta — projects, dashboard, review cockpit (Inv. 11, amended A11-3).

``review_list.page`` is a pure read. This module imports NO kbcore knowledge-write
function (the per-module write-name test enforces it); the /review cockpit's
reject/dismiss buttons POST to the CONFINED kbweb.views_write routes, whose caps
and CSRF context come from :func:`views_write.review_resolve_ctx` (rendering, not
mutation). The detail-JSONB scrub for non-owner reviewers lives in kbcore.review_list.
"""

from __future__ import annotations

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from kbcore import project_guide, scope
from kbcore.browse import list_tags
from kbcore.config import settings
from kbcore.errors import NotFound
from kbcore.items import list_projects, timeline
from kbcore.review_list import ALL, SHOWS, WAITING, page
from kbcore.stats import stats, usage_stats
from kbweb import views_admin_invite, views_write
from kbweb.charts import bar_rows, stacked_segments, trend_rows
from kbweb.ui import templates

_STATUS_ORDER = ("active", "superseded", "duplicate", "archived")
_TRUST_ORDER = ("verified", "unverified")


def projects_view(request: Request) -> Response:  # GET /projects
    return templates.TemplateResponse(request, "projects.html", {"projects": list_projects()})


def project_view(request: Request) -> Response:  # GET /project/{name}
    name = request.path_params["name"]
    info = next((p for p in list_projects() if p.name == name), None)
    if info is None:
        # Withheld (public-only) and missing look identical — list_projects is
        # already scope-gated, so this leaks no existence signal.
        raise NotFound(f"project {name} does not exist")
    return templates.TemplateResponse(
        request,
        "project.html",
        {
            "p": info,
            "guide": project_guide.get(name),
            "entries": timeline(name, limit=25),
            "tags": list_tags(project=name, limit=40),
        },
    )


def stats_view(request: Request) -> Response:  # GET /stats — the dashboard
    """Corpus dashboard. Phase-3 expansion (PLAN.md §10): the new series come from
    ``kbcore.stats.stats`` — every aggregate there composes the SAME
    ``project_predicate`` as the original counters, so a grantee's trend and tag
    numbers never include withheld projects. ``kbcore.stats.usage_stats``
    (access_log analytics) is OWNER-ONLY and fetched only for the owner — a
    grantee's page carries no usage section at all."""
    s = stats()
    usage = usage_stats() if scope.current().is_owner else None
    return templates.TemplateResponse(
        request,
        "stats.html",
        {
            "s": s,
            "type_rows": bar_rows(s["by_type"]),
            "project_rows": bar_rows(s["by_project"], href_fmt="/project/{}"),
            "status_segs": stacked_segments(s["by_status"], _STATUS_ORDER),
            "trust_segs": stacked_segments(s["by_trust"], _TRUST_ORDER),
            "week_rows": trend_rows([(w["week"], w["count"]) for w in s["items_per_week"]]),
            "tag_rows": bar_rows(s["top_tags"], href_fmt="/tags/{}"),
            "usage": usage,
            "usage_week_rows": (
                trend_rows([(w["week"], w["count"]) for w in usage["events_per_week"]])
                if usage
                else []
            ),
            "usage_tool_rows": bar_rows(usage["by_tool"]) if usage else [],
            "usage_principal_rows": bar_rows(usage["by_principal"]) if usage else [],
        },
    )


# What the tabs of /review are called. A kind without open rows has none.
_REVIEW_TABS = {
    WAITING: "waits for you",
    "web_contribution": "web proposals",
    "search_regression": "search test",
    "contradiction": "contradictions",
    "dup_cluster": "duplicates",
    "unverified_extraction": "machine notes",
    "confirm": "worth a yes",
    ALL: "everything",
}


def review_view(request: Request) -> Response:  # GET /review — cockpit (list + resolve buttons)
    # A11-3 deliverable 4: no longer owner-only. The review_queue.detail JSONB scrub
    # landed in kbcore.review_list (an allowlist projection that drops
    # cross-project titles/ids for non-owners), so a reviewer may list its granted
    # rows safely. CAP_REVIEW_READ gates the zone (SessionAuthMiddleware); this is
    # the byte-404 layer-2 backstop (the views_export/_owner_or_404 pattern).
    try:
        if not scope.current().has_cap(scope.CAP_REVIEW_READ):
            raise HTTPException(status_code=404)
    except RuntimeError:  # unset principal under server mode — never assume owner
        raise HTTPException(status_code=404) from None
    asked = request.query_params
    start = WAITING if scope.current().is_owner else ALL  # nothing waits for a reviewer alone
    show = asked["show"] if asked.get("show") in SHOWS else start
    project, before = asked.get("project", ""), asked.get("before", "")
    if not (before.isascii() and before.isdigit() and len(before) < 19):  # a bigint
        before = ""
    found = page(show, project or None, int(before) if before else None)
    url = views_write.review_url
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "entries": found.entries,
            "tabs": [
                (label, found.open[name], url(name, project), name == show)
                for name, label in _REVIEW_TABS.items()
                if name in (start, show, ALL) or (found.open.get(name) and name != WAITING)
            ],
            "here": {"show": show, "project": project, "before": before},
            "older": url(show, project, str(found.before)) if found.before else "",
            "all_projects": url(show),
            **views_write.review_resolve_ctx(request),
        },
    )


def setup_view(request: Request) -> Response:  # GET /setup — connect a target machine
    """Owner-only instructions for connecting a target machine."""
    scope.require_owner("the setup page")
    base = settings.kb_public_url.rstrip("/")
    return templates.TemplateResponse(
        request,
        "setup.html",
        {
            # Empty base (KB_PUBLIC_URL unset) must not render a bare, misleading
            # "/mcp" — leave it blank so the page degrades instead of lying.
            "mcp_url": f"{base}/mcp" if base else "",
            "rest_url": (settings.kb_public_rest_url or "").rstrip("/"),
            "web_url": settings.kb_web_public_url.rstrip("/"),
        },
    )


def welcome_view(request: Request) -> Response:  # GET /welcome
    """Getting-started page for ANY signed-in principal (grantee AND owner).

    A pure read with NO oracle: a grantee's project list comes straight from its
    own resolved scope (``scope.current().read_projects``) — nothing here can
    list all projects for a non-owner. The owner just gets an "everything is
    visible" note. Per-tier (PLAN.md §10): ``caps`` is the principal's OWN
    capability set — never a cross-tier catalog, so a guest learns nothing
    about features other tiers have. Anonymous requests never reach this view:
    the session middleware redirects them to /login like every other data route."""
    p = scope.current()
    mcp_url, web_url = views_admin_invite.public_urls()
    return templates.TemplateResponse(
        request,
        "welcome.html",
        {
            "who": p.name,
            "kind": p.kind or "",
            "owner_all": p.is_owner,
            "granted": sorted(p.read_projects),
            "caps": sorted(p.caps),
            # Role-aware copy (Phase 3): the what-you-can-do line reflects THIS
            # principal's tier — a guest reads a search-only description, never
            # a catalog of features other tiers have.
            "can_browse": p.has_cap(scope.CAP_BROWSE),
            "mcp_url": mcp_url,
            "web_url": web_url,
        },
    )


ROUTES = [
    Route("/projects", projects_view),
    Route("/project/{name}", project_view),
    Route("/stats", stats_view),
    Route("/review", review_view),
    Route("/setup", setup_view),
    Route("/welcome", welcome_view),
]
