"""kbcore.recall_count — which note recall shows most often (PLAN.md §9).

Nobody asks for what recall prints, and every session reads it. A note that comes back at every
prompt is often one that says nothing to any of them, such as a sentence that a new version of
Claude Code puts around its texts and that :mod:`kbcore.program_text` does not know yet.
"""

from __future__ import annotations

from kbcore.db import connect
from kbcore.recall import TOOL


def most_shown(days: int = 7) -> dict[str, int] | None:
    """The note with the most lines in the last ``days``: its ``id``, its ``lines`` and the
    ``total`` of all notes. None if recall showed nothing. Read-only."""
    with connect() as conn:
        row = conn.execute(
            "SELECT item_id, count(*), sum(count(*)) OVER () FROM access_log "
            "WHERE tool = %s AND ts > now() - make_interval(days => %s) "
            "GROUP BY item_id ORDER BY 2 DESC, 1 LIMIT 1",
            (TOOL, days),
        ).fetchone()
    return None if row is None else {"id": row[0], "lines": row[1], "total": int(row[2])}
