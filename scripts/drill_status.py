#!/usr/bin/env python3
"""Write down how a restore drill ended: restore-drill.json, which the morning push reads.

  drill_status.py STATE_DIR MODE IDENTITY RESULT DUMP SETTINGS_SHAPE SETTINGS_MEMBERS

What is known about the offsite copy outlives the drills of the copies on this disk that follow,
because they say nothing about it. Two dates move on into their record: ``offsite_proven_at``, which
backup_status.py takes from there, and ``offsite_failed_at`` when a proof has failed since.
"""

import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

KEYS = ("mode", "identity", "result", "dump", "settings_shape", "settings_members")


def offsite_dates(path: Path) -> dict[str, str]:
    """The two dates, as far as the record in ``path`` knows them."""
    try:
        drill = json.loads(path.read_text(encoding="utf-8"))
        dates = {key: drill.get(key) for key in ("offsite_proven_at", "offsite_failed_at")}
        if drill.get("mode") == "offsite":
            key = "offsite_proven_at" if drill.get("result") == "pass" else "offsite_failed_at"
            dates[key] = drill.get("time")
    except (OSError, ValueError, AttributeError):
        return {}
    return {key: at for key, at in dates.items() if at}


def main() -> None:
    root, *values = sys.argv[1:]
    path = Path(root) / "restore-drill.json"
    data = {"time": datetime.now(UTC).isoformat(), **dict(zip(KEYS, values, strict=True))}
    if (data["mode"], data["result"]) != ("offsite", "pass"):
        data |= offsite_dates(path)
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
