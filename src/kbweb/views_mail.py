"""kbweb.views_mail — OWNER-ONLY session-mail channels and pools (Amendments A11-4, A11-5).

The owner decides here

* which CHANNELS there are, and which Claude sessions are let into each one. A session that
  asks to join gives its user the address of that channel's page;
* which projects' sessions may write to each other directly: those in one POOL, besides the
  sessions of one project, which always can.

This is AUTHORIZATION CONFIG, the parallel of the project shares in :mod:`kbweb.views_admin`,
and never knowledge. The pages show what is said in a channel, which is open to everyone in
it, but never the text of a direct message.

The gate is views_admin's, reused as it is: the ROUTE_CAPS wall answers a non-owner with
the byte-identical unknown-path 404, every view checks the owner again, and every POST
needs the same-origin check and the owner's CSRF token. kbcore refuses a caller who is not
the owner a third time.
"""

from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from kbcore import mail_channel_admin, mail_identity, mail_pools, mail_posts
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
            "channels": mail_channel_admin.overview(),
            "pools": mail_pools.list_pools(),
            "boxes": mail_identity.overview(),
            "hub": mail_identity.hub(),
            "projects": [p.name for p in list_projects()],
            "csrf": auth.issue_csrf(auth.OWNER_IDENTITY),
            "error": error,
        },
        status_code=status_code,
    )


def mail_view(request: Request) -> Response:  # GET /mail
    _owner_or_404()
    return _page(request)


def _number(form: FormData, name: str, what: str) -> int:
    raw = str(form.get(name) or "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise InvalidOperation(f"choose {what}")
    return int(raw)


async def change_pools(request: Request) -> Response:  # POST /mail/pools
    """One form target for the four pool actions; an unknown action changes nothing."""
    return await run_in_threadpool(_change_pools, request, await _authorized_form(request))


def _change_pools(request: Request, form: FormData) -> Response:
    action = str(form.get("action") or "")
    project = str(form.get("project") or "").strip()
    try:
        if action == "create":
            mail_pools.create_pool(str(form.get("name") or ""))
        elif action == "delete":
            mail_pools.delete_pool(_number(form, "pool", "a pool"))
        elif action == "add":
            mail_pools.add_project(_number(form, "pool", "a pool"), project)
        elif action == "remove":
            mail_pools.remove_project(_number(form, "pool", "a pool"), project)
        else:
            raise InvalidOperation("unknown action")
    except (InvalidOperation, NotFound) as e:  # only the owner ever sees this page
        return _page(request, error=str(e), status_code=400)
    return RedirectResponse("/mail", status_code=303)


def _channel_page(
    request: Request, channel_id: int, *, error: str | None = None, status_code: int = 200
) -> Response:
    board, others = mail_posts.posts_for_owner(channel_id)
    return templates.TemplateResponse(
        request,
        "mail_channel.html",
        {
            "channel": mail_channel_admin.get_channel(channel_id),
            "board": board,
            "others": others,
            "csrf": auth.issue_csrf(auth.OWNER_IDENTITY),
            "error": error,
        },
        status_code=status_code,
    )


def channel_view(request: Request) -> Response:  # GET /mail/channel/{id}
    """The page whose address a session gives its user when it asks to join."""
    _owner_or_404()
    return _channel_page(request, request.path_params["channel_id"])


async def change_channels(request: Request) -> Response:  # POST /mail/channels
    """One form target for everything the owner decides about channels.

    Off the event loop: a decision waits while a message is being stored, and everybody
    else's pages must not wait with it."""
    return await run_in_threadpool(_change_channels, request, await _authorized_form(request))


def _change_channels(request: Request, form: FormData) -> Response:
    action = str(form.get("action") or "")
    address = str(form.get("address") or "")
    purpose = str(form.get("purpose") or "")
    channel = None
    try:
        if action == "create":
            channel = mail_channel_admin.create_channel(str(form.get("name") or ""), purpose)
        else:
            channel = _number(form, "channel", "a channel")
            if action == "purpose":
                mail_channel_admin.set_purpose(channel, purpose)
            elif action == "admit":  # exactly what the page showed, or nothing
                shown = str(form.get("shown") or "")
                mail_channel_admin.decide(channel, address, admit=True, shown=shown)
            elif action == "refuse":
                mail_channel_admin.decide(channel, address, admit=False)
            elif action == "take-down":
                mail_posts.take_down_for_owner(channel, _number(form, "number", "a post"))
            elif action == "close":
                mail_channel_admin.close_channel(channel)
                channel = None
            else:
                raise InvalidOperation("unknown action")
    except (InvalidOperation, NotFound) as e:  # only the owner ever sees these pages
        try:
            return _channel_page(request, channel or 0, error=str(e), status_code=400)
        except NotFound:
            return _page(request, error=str(e), status_code=400)
    return RedirectResponse(f"/mail/channel/{channel}" if channel else "/mail", status_code=303)


ROUTES = [
    Route("/mail", mail_view),
    Route("/mail/pools", change_pools, methods=["POST"]),
    Route("/mail/channel/{channel_id:int}", channel_view),
    Route("/mail/channels", change_channels, methods=["POST"]),
]
