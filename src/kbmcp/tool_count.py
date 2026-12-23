"""kbmcp.tool_count — count every tool call (:mod:`kbcore.tool_calls`)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastmcp.server.middleware import Middleware, MiddlewareContext

from kbcore import tool_calls

# One thread of its own: the answer never waits for the number.
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tool-count")


class ToolCountMiddleware(Middleware):
    """An error is an answer that the caller sees as one, a refusal included. A name that is
    no tool of this server is not counted: callers would choose what is stored."""

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        name, failed = context.message.name, True
        try:
            result = await call_next(context)
            failed = False
            return result
        finally:
            server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
            if not failed or (server and await server.get_tool(name) is not None):
                _writer.submit(tool_calls.note, name, failed=failed)
