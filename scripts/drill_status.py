#!/usr/bin/env python3
"""Write down how a restore drill ended: restore-drill.json, which the morning push reads.

  drill_status.py STATE_DIR MODE IDENTITY RESULT DUMP SETTINGS_SHAPE SETTINGS_MEMBERS

The date on which the offsite copy was last proven outlives the drills that follow: as
``offsite_proven_at`` it moves on into their record. backup_status.py takes it from there.
"""

import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

KEYS = ("mode", "identity", "result", "dump", "settings_shape", "settings_members")


def proven_at(path: Path) -> str | None:
    """When the offsite copy was last proven, as far as the record in ``path`` knows."""
    try:
        drill = json.loads(path.read_text(encoding="utf-8"))
        proof = (drill.get("mode"), drill.get("result")) == ("offsite", "pass")
        return drill.get("time" if proof else "offsite_proven_at")
    except (OSError, ValueError, AttributeError):
        return None


def main() -> None:
    root, *values = sys.argv[1:]
    path = Path(root) / "restore-drill.json"
    data = {"time": datetime.now(UTC).isoformat(), **dict(zip(KEYS, values, strict=True))}
    is_proof = (data["mode"], data["result"]) == ("offsite", "pass")
    if not is_proof and (before := proven_at(path)):
        data["offsite_proven_at"] = before
    fd, name = tempfile.mkstemp(prefix=".restore-drill-", dir=root)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


if __name__ == "__main__":
    main()
