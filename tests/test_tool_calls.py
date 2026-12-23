"""Every call of an MCP tool is counted, and nothing else about it is kept."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from kbcore import db, tool_calls
from kbmcp import tool_count


def _settled() -> dict[str, tuple[int, int]]:
    """``tool -> (calls, errors)`` once the writer has caught up."""
    tool_count._writer.submit(lambda: None).result(timeout=30)
    return {use.tool: (use.calls, use.errors) for use in tool_calls.usage()}


def test_every_call_is_counted_by_name_and_outcome(kb):
    from kbmcp.server import mcp

    async def run():
        async with Client(mcp) as client:
            await client.call_tool("kb_stats", {})
            await client.call_tool("kb_stats", {})
            for name, args in (
                ("kb_get", {"id": 999999}),  # there is no such item
                ("kb_get", {"wrong": 1}),
                ("no_such_tool_" + "x" * 50, {}),
            ):
                with pytest.raises(ToolError):
                    await client.call_tool(name, args)

    asyncio.run(run())
    assert _settled() == {"kb_stats": (2, 0), "kb_get": (2, 2)}


def test_the_answer_does_not_depend_on_the_count(kb, monkeypatch):
    from kbmcp.server import mcp

    def broken():
        raise RuntimeError("no table")

    monkeypatch.setattr(tool_calls, "transaction", broken)

    async def run():
        async with Client(mcp) as client:
            return await client.call_tool("kb_stats", {})

    assert "items:" in asyncio.run(run()).content[0].text
    assert _settled() == {}


def test_old_days_are_left_out_and_the_command_names_the_unused(kb):
    from kbcli.main import app

    tool_calls.note("kb_search", failed=False)
    tool_calls.note("kb_search", failed=True)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO tool_calls VALUES (current_date - 40, 'kb_trace', 7, 0), "
            "(current_date - 20, 'kb_search', 3, 0)"
        )
    assert [(use.tool, use.calls) for use in tool_calls.usage(30)] == [("kb_search", 5)]
    assert {use.tool for use in tool_calls.usage(60)} == {"kb_search", "kb_trace"}
    out = CliRunner().invoke(app, ["tools"]).output
    assert "5  kb_search" in out and "1 failed" in out
    assert "not once in 30 days:" in out and "kb_trace" in out.split("not once")[1]
    assert "kb_search" not in out.split("not once")[1]
