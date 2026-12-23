"""kbworker.contradiction_walk — the project where the nightly contradiction scan starts.

All projects share one budget of pairs per run, 40 on a weekday, and the scan took them by
name from the top every night. The first projects used the budget up, so the later ones were
judged at weekends only. The scan now starts with the project after the last one it reached.

THE PLACE IS A NON-KNOWLEDGE MARKER in ``KB_STATE_DIR`` (summary_stamps' home and pattern):
``{"project": <name>, "at": <UTC time>}``. Fail-open: without a readable file the scan starts
at the top, as it used to, and a file that cannot be written costs one night of that.
"""

from __future__ import annotations

import json
import logging
from bisect import bisect_right
from datetime import UTC, datetime
from pathlib import Path

from kbcore.config import settings

logger = logging.getLogger("kbworker.consolidate")

WALK_FILE = "contradiction-walk.json"


def _path() -> Path:
    """``$KB_STATE_DIR/contradiction-walk.json`` (tests point KB_STATE_DIR at tmp_path)."""
    return Path(settings.kb_state_dir).expanduser() / WALK_FILE


def from_next(projects: list[str]) -> list[str]:
    """``projects``, starting behind the one that the previous scan reached last. That one may
    be gone since: the place is found by its name, so they are sorted here first (the
    database sorts by its own rules)."""
    try:
        last = json.loads(_path().read_text(encoding="utf-8"))["project"]
        order = sorted(projects)
        start = bisect_right(order, last)
    except FileNotFoundError:
        return list(projects)
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("contradiction walk at %s unreadable; the scan starts at the top", _path())
        return list(projects)
    return order[start:] + order[:start]


def reached(project: str) -> None:
    """Remember that the scan came to ``project``. Written before its pairs are judged: a
    project that fails every night must not hold up the ones behind it."""
    path = _path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps({"project": project, "at": datetime.now(UTC).isoformat()}), encoding="utf-8"
        )
        tmp.replace(path)  # atomic on POSIX, like the other markers
    except OSError:
        logger.warning("contradiction walk at %s not writable; the next scan repeats it", path)
