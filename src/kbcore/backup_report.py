"""Read the previous consolidation report backup metadata."""

from typing import Any

from kbcore.db import connect


def previous_backup() -> dict[str, Any]:
    """Backup metadata from the preceding consolidation report, if present."""
    with connect() as conn:
        row = conn.execute(
            "SELECT meta FROM items WHERE project = %s AND type = %s "
            "AND meta->>'consolidation' = 'true' ORDER BY created_at DESC, id DESC LIMIT 1",
            ("kb-system", "report"),
        ).fetchone()
    meta = row[0] if row and isinstance(row[0], dict) else {}
    backup = meta.get("backup")
    return backup if isinstance(backup, dict) else {}
