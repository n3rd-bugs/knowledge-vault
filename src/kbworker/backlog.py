"""Count the windows the models still have to read, one session at a time."""

from time import monotonic
from typing import Any

from kbcore import ingest_queue, queue_flow
from kbcore.config import settings
from kbworker import prep

COUNT_SECONDS = 180
ON_BATTERY = 60


def _unread(uri: str, rows: list[dict[str, Any]]) -> int:
    windows, _, _ = prep.group_windows(rows, uri, for_drain=False)
    if settings.kb_drain_window_checkpoint and len(windows) > 1:
        done = ingest_queue.resume_windows(rows[0]["meta"], windows).done
        return len(windows) - len(done)
    return len(windows)


def count_windows(seconds: float = COUNT_SECONDS) -> int | None:
    """A partial count would make the queue look shorter than it is."""
    deadline = monotonic() + seconds
    total = 0
    for group in queue_flow.waiting_texts():
        if monotonic() >= deadline:
            return None
        try:
            rows = ingest_queue.pinned_rows(group, settings.kb_drain_window_checkpoint)
            total += _unread(group["group_uri"], rows)
            # A live session's later rows wait for a turn of their own.
            if len(rows) < len(group["rows"]):
                total += _unread(group["group_uri"], group["rows"][len(rows) :])
        except Exception:
            pass  # Only the drain reports bad text and marks its rows.
        if monotonic() >= deadline:
            return None
    return total if monotonic() < deadline else None
