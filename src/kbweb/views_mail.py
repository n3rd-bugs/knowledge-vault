"""kbweb.views_mail — OWNER-ONLY session-mail pools (Amendment A11-4, 2026-12-18).

The owner decides here which projects' Claude sessions may write to each other: projects
in one pool can, and sessions of one project always can. This is AUTHORIZATION CONFIG,
the parallel of the project shares in :mod:`kbweb.views_admin`, and never knowledge. The
page shows which mailboxes exist and how many messages wait in each, but no message text.

The gate is views_admin's, reused as it is: the ROUTE_CAPS wall answers a non-owner with
the byte-identical unknown-path 404, every view checks the owner again, and every POST
needs the same-origin check and the owner's CSRF token. kbcore.mail_pools refuses a
caller who is not the owner a third time.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from kbcore import mail_identity, mail_pools
from kbcore.errors import InvalidOperation, NotFound
from kbcore.items import list_projects
from kbweb import auth
from kbweb.ui import templates
from kbweb.views_admin import _authorized_form, _owner_or_404


def _page(request: Request, *, error: str | None = None, status_code: int = 200) -> Response:
    return templates.TemplateResponse(
        request,
        "mail.html",
        {
            "pools": mail_pools.list_pools(),
            "boxes": mail_identity.overview(),
            "projects": [p.name for p in list_projects()],
            "csrf": auth.issue_csrf(auth.OWNER_IDENTITY),
            "error": error,
        },
        status_code=status_code,
    )


def mail_view(request: Request) -> Response:  # GET /mail
    _owner_or_404()
    return _page(request)


async def change_pools(request: Request) -> Response:  # POST /mail/pools
    """One form target for the four pool actions; an unknown action changes nothing."""
    form = await _authorized_form(request)
    action = str(form.get("action") or "")
    project = str(form.get("project") or "").strip()
    raw_id = str(form.get("pool") or "")
    try:
        if action == "create":
            mail_pools.create_pool(str(form.get("name") or ""))
        elif not raw_id.isascii() or not raw_id.isdigit() or len(raw_id) > 18:
            raise InvalidOperation("choose a pool")
        elif action == "delete":
            mail_pools.delete_pool(int(raw_id))
        elif action == "add":
            mail_pools.add_project(int(raw_id), project)
        elif action == "remove":
            mail_pools.remove_project(int(raw_id), project)
        else:
            raise InvalidOperation("unknown action")
    except (InvalidOperation, NotFound) as e:  # only the owner ever sees this page
        return _page(request, error=str(e), status_code=400)
    return RedirectResponse("/mail", status_code=303)


ROUTES = [
    Route("/mail", mail_view),
    Route("/mail/pools", change_pools, methods=["POST"]),
]
