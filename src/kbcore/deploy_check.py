"""kbcore.deploy_check — the deploy preflight's questions for the database (read-only).

``scripts/deploy.sh`` (``make deploy``, runbook KB 68364) asks this through the host venv
before it touches anything live, and again right before it restarts kb-worker:

* JOBS. kb-worker runs consolidation requests and deep-search jobs IN-PROCESS (KB 55592):
  a restart kills a running one. A ``running`` row claimed at or after the live worker's
  start is BUSY — refuse. One claimed before it belongs to a worker that is gone (a restart,
  an OOM kill; deep_search_jobs has no reaper), so it is reported as an ORPHAN and the
  deploy proceeds — refusing on it would block every deploy until someone wrote SQL.
  ``pending`` rows are fine: the restarted worker claims them.
* MIGRATIONS. A landing whose ``migrations/*.sql`` the database has not applied would run
  new code on the old schema and pass every HTTP check: refuse, ``make migrate`` first.

``python -m kbcore.deploy_check <worker_start_epoch>`` (0 = no live worker: every running
row is an orphan) prints ONE line — ids and counts only, never a deep-search question,
which can be client content — and exits 0 = proceed, 1 = refuse, 2 = the check failed
(the deploy refuses: fail closed). The queues' SQL otherwise lives in :mod:`kbcore.jobs`,
which sits at the 300-line ceiling.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime

from kbcore import migrate
from kbcore.db import connect


def running_jobs() -> list[tuple[str, int, datetime | None]]:
    """``(queue, id, started_at)`` of every on-demand job in state ``running``."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT 'consolidation', id, started_at FROM consolidation_requests "
            "WHERE status = 'running' "
            "UNION ALL SELECT 'deep_search', id, started_at FROM deep_search_jobs "
            "WHERE status = 'running' ORDER BY 1, 2"
        ).fetchall()
    return [(r[0], int(r[1]), r[2]) for r in rows]


def verdict(worker_start: float) -> tuple[int, str]:
    """``(exit code, the one line)`` for a worker started at ``worker_start`` (epoch s)."""
    since = datetime.fromtimestamp(worker_start, UTC) if worker_start > 0 else None
    busy, orphans = [], []
    for queue, job_id, started in running_jobs():
        live = since is not None and started is not None and started >= since
        (busy if live else orphans).append(f"{queue} {job_id}")
    if busy:
        return 1, f"kb-worker is running on-demand job(s): {', '.join(busy)}; deploy after"
    if todo := migrate.pending():
        return 1, f"migration(s) not applied: {', '.join(todo)}; run make migrate first"
    note = f"; orphaned 'running' row(s) of a gone worker: {', '.join(orphans)}" if orphans else ""
    return 0, f"no job in flight, schema current{note}"


def main(argv: list[str]) -> int:
    try:
        code, line = verdict(float(argv[0]) if argv else 0.0)
    except Exception as e:  # noqa: BLE001 — a failed check must refuse, never pass
        code, line = 2, f"deploy check failed: {e.__class__.__name__}"
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
