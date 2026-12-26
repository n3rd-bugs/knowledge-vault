"""kbweb.views_said — the words of past conversations, for the owner alone (kbcore.said).

The search page offers a box "also in conversations", and each passage has a page that shows what
was said around it. Both exist only for the owner and only with KB_SAID: everybody else gets the
search page without the box, and for ``/said/…`` the 404 of a page that does not exist (the wall is
``kbweb.server.ROUTE_CAPS``).
"""

from __future__ import annotations

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from kbcore import said
from kbcore.config import settings
from kbcore.render_said import WARNING, facts, notice
from kbweb.ui import str_param, templates

SHOWN = 10  # passages below the notes


def on_search_page(request: Request, query: str) -> dict[str, object]:
    """What the search page needs: whether it offers the box, and the passages if it is ticked."""
    offered = settings.kb_said and request.state.principal.is_owner
    wanted = offered and request.query_params.get("said") == "1"
    context: dict[str, object] = {"offers_said": offered, "f_said": wanted}
    if wanted and query:
        project = str_param(request, "project")
        waiting = said.waiting(project)
        found = said.search(query, project=project, k=SHOWN)
        context |= _shown(found)
        context["said_notice"] = notice(found, project, waiting)
    return context


def said_view(request: Request) -> Response:  # GET /said/{passage}
    if not (settings.kb_said and request.state.principal.is_owner):
        raise HTTPException(status_code=404)
    asked = request.path_params["passage"]
    context = {"asked": asked, **_shown(said.around(asked))}
    return templates.TemplateResponse(request, "said.html", context)


def _shown(passages: list) -> dict[str, object]:
    return {"passages": passages, "said_warning": WARNING, "said_facts": facts}


ROUTES = [Route("/said/{passage:int}", said_view)]
