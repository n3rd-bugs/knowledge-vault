"""kbcore.tool_calls — how often each MCP tool is called, and how often it fails.

One row per day and tool (migration 025), numbers only: no caller, no argument, no text. It
answers which tools nobody uses and which one is broken. Not knowledge (CLAUDE.md rule 5).
The owner's list of the sessions is counted here as well, by the place where it was looked at:
``web.status``, ``cli.status`` (kbcore.session_board). So are the requests to save, by project
(:mod:`kbcore.save_request`), and the lines for the phone: ``turn_note`` about a finished turn, as
an error where no model wrote it (:mod:`kbcore.turn_note`), and ``dialog_note`` about a dialog that
stayed open (:mod:`kbcore.dialog_note`).
"""

from __future__ import annotations

import logging
from datetime import date

from pydantic import BaseModel

from kbcore.db import connect, fail_fast, transaction

logger = logging.getLogger("kbcore.tool_calls")


class ToolUse(BaseModel):
    """One tool over a time."""

    tool: str
    calls: int
    errors: int
    last: date


def note(tool: str, *, failed: bool) -> None:
    """Count one call of ``tool``. Never raises: a number is not worth an answer."""
    try:
        with fail_fast(), transaction() as conn:
            conn.execute(
                "INSERT INTO tool_calls (day, tool, calls, errors) "
                "VALUES ((now() AT TIME ZONE 'UTC')::date, %s, 1, %s) "
                "ON CONFLICT (day, tool) DO UPDATE "
                "SET calls = tool_calls.calls + 1, errors = tool_calls.errors + EXCLUDED.errors",
                (tool, int(failed)),
            )
    except Exception:  # noqa: BLE001 — see above
        logger.warning("a call of %s was not counted", tool, exc_info=True)


def usage(days: int = 30) -> list[ToolUse]:
    """What was called in the last ``days`` days, today included, the most used first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT tool, sum(calls), sum(errors), max(day) FROM tool_calls "
            "WHERE day > (now() AT TIME ZONE 'UTC')::date - %s::int "
            "GROUP BY tool ORDER BY sum(calls) DESC, tool",
            (max(1, days),),
        ).fetchall()
    return [ToolUse(tool=r[0], calls=r[1], errors=r[2], last=r[3]) for r in rows]
