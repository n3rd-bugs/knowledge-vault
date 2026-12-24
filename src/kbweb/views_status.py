"""kbweb.views_status — the owner's page /status: where every Claude session stands.

One look at all projects: how the KB itself is, which sessions wait for the owner, and what the
others said last (kbcore.session_board). Nothing can be changed here. While ``KB_STATUS_DAYS``
is 0 there is no such page, for the owner either (``kbweb.server.switched_off``).
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from kbcore.session_board import ARRIVES, board
from kbweb.ui import templates
from kbweb.views_admin import _owner_or_404


def status_view(request: Request) -> Response:  # GET /status
    _owner_or_404()
    return templates.TemplateResponse(
        request, "status.html", {"board": board("web.status"), "arrives": ARRIVES}
    )


ROUTES = [Route("/status", status_view)]
