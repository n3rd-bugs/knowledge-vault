"""kbmcp.tools_status — kb_status: where every Claude session stands, in claude.ai and on the phone.

The list of ``kb status`` and of the owner's page /status (kbcore.session_board) as text. A
machine's token is refused, because the list holds the sessions of all projects. While
``KB_STATUS_DAYS`` is 0 there is no such tool.
"""

from __future__ import annotations

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from kbcore import session_board
from kbcore.config import settings
from kbcore.errors import KBError, client_text
from kbmcp import ANNOTATIONS_READ


def kb_status(project: str | None = None) -> str:
    """Where every project's sessions stand and which wait for the user. Call it when the user
    asks for the status of everything or of another project; answer about this session yourself.
    """
    try:
        return session_board.as_text(session_board.board(project=project))
    except KBError as e:
        raise ToolError(client_text(e)) from e


def register(mcp: FastMCP) -> None:
    if settings.kb_status_days > 0:
        mcp.tool(kb_status, annotations=ANNOTATIONS_READ)
