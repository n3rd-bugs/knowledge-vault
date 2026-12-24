"""kbworker.watcher — inbox watcher + ingest (Phase 3, PLAN.md §7.1).

Watches ``KB_INBOX`` (watchdog events + a 30 s poll fallback) and ingests each
dropped file through :func:`kbcore.ingest.ingest`. The original bytes are
archived zstd-compressed under ``KB_RAW`` (that copy is canonical), so the
inbox file is removed after a successful ingest — or after a duplicate no-op,
since the archive already holds it. The same loop runs the daily repo docs
scan over ``KB_GIT_REPOS`` (§7.5), cuts conversations into passages
(:mod:`kbworker.said_build`), notices when the nightly pass sends no report
(:mod:`kbworker.silence_watch`) and makes notes of what the owner answered in question dialogs
(:mod:`kbworker.answers`). Run: ``python -m kbworker.watcher``.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from kbcore import jobs, logsafe
from kbcore.config import settings
from kbcore.deepsearch import deep_search
from kbcore.errors import client_text
from kbcore.ingest import archive_original, ingest
from kbworker import (
    answers,
    consolidate,
    container_watch,
    eval_cases,
    reposcan,
    said_build,
    silence_watch,
)
from kbworker.watcher_parsers import is_supported, parse

logger = logging.getLogger("kbworker.watcher")

POLL_INTERVAL = 30.0  # §7.1 poll fallback for events watchdog may miss
REPOSCAN_INTERVAL = 86_400.0  # daily docs scan over KB_GIT_REPOS (§7.5)
STABLE_DELAY = 0.5  # partial-write guard: wait for size to settle
STABLE_TRIES = 20  # up to ~10s for a slow write to finish before we give up

# Serialize processing so a watchdog event and the poll pass can't fight over
# the same file. Ingest is idempotent, so a race is harmless, but the lock
# keeps DB churn and log noise down.
_LOCK = threading.Lock()


def _project_and_uri(path: Path) -> tuple[str, str]:
    """Project = first-level subfolder under the inbox (else 'unsorted');
    uri = the inbox-relative path (§7.1)."""
    rel = path.resolve().relative_to(settings.inbox.resolve())
    parts = rel.parts
    project = parts[0] if len(parts) > 1 else "unsorted"
    return project, str(rel)


def process_file(path: Path) -> int | None:
    """Ingest one inbox file and remove it. Returns the item id, or None.

    This is the unit the tests drive directly. The archived copy under KB_RAW
    is canonical, so the inbox file is always removed afterwards — even when no
    item is created (duplicate, or no extractable text). In both of those cases
    the raw bytes are archived FIRST so a distinct original is never lost.
    """
    project, uri = _project_and_uri(path)
    parsed = parse(path)

    if not parsed.text.strip():
        # Scanned/image PDF, empty DOCX, blank file: an empty body yields a
        # chunk-less, search-invisible item. Archive the original and drop it
        # from the inbox instead of ingesting a ghost (review finding).
        archive_original(project, parsed.raw)
        path.unlink(missing_ok=True)
        logger.warning("inbox %s: no extractable text; archived raw, not ingested", uri)
        return None

    item_id = ingest(
        project,
        parsed.type,
        title=path.name,
        body=parsed.text,
        kind="file",
        uri=uri,
        trust="verified",
        raw_content=parsed.raw,
        is_source=parsed.is_source,
    )
    if item_id is None:
        # Dedup no-op: ingest archived nothing this round, so archive here to
        # preserve a distinct original whose scrubbed body collided with a
        # previously ingested one (review finding).
        archive_original(project, parsed.raw)
        logger.info("inbox %s: duplicate content (archived copy is canonical)", uri)
    else:
        logger.info("inbox %s: ingested item %s (project=%s)", uri, item_id, project)
    path.unlink(missing_ok=True)
    return item_id


def _wait_stable(path: Path) -> bool:
    """True only once two consecutive size reads match (partial-write guard).

    A still-growing file that never settles within STABLE_TRIES returns False,
    so the caller leaves it in the inbox for a later poll rather than ingesting
    a truncated body and unlinking mid-write (review finding: this used to
    return True after exhausting its tries).
    """
    last = -1
    for _ in range(STABLE_TRIES):
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size == last:
            return True
        last = size
        time.sleep(STABLE_DELAY)
    return False


def _safe_process(path: Path) -> None:
    """Process a path defensively — never let one bad file kill the watcher."""
    with _LOCK:
        try:
            if not path.is_file() or not is_supported(path):
                return
            if not _wait_stable(path):
                return
            process_file(path)
        except FileNotFoundError:
            return
        except Exception:  # noqa: BLE001 — a bad drop must not stop the loop
            logger.exception("failed to process inbox file %s", path)


def scan_inbox() -> None:
    """Poll pass: process every supported file currently in the inbox tree."""
    inbox = settings.inbox
    if not inbox.exists():
        return
    for path in sorted(inbox.rglob("*")):
        if path.is_file() and is_supported(path):
            _safe_process(path)


class _InboxHandler(FileSystemEventHandler):
    """Route watchdog create/modify/move events to the processor."""

    def _handle(self, path_str: str) -> None:
        path = Path(path_str)
        if is_supported(path):
            _safe_process(path)

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._handle(event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._handle(event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._handle(event.dest_path)


def main() -> None:
    """Run the watcher loop: watchdog observer + poll fallback + daily reposcan."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logsafe.install(logsafe.WORKER_MAX_MESSAGE)  # no secret reaches journald, any library
    inbox = settings.inbox
    inbox.mkdir(parents=True, exist_ok=True)
    logger.info("watching inbox %s (poll every %ss)", inbox, int(POLL_INTERVAL))

    observer = Observer()
    observer.schedule(_InboxHandler(), str(inbox), recursive=True)
    observer.start()

    last_reposcan: float | None = None  # None ⇒ due immediately at startup
    last_silence: float | None = None
    last_containers: float | None = None
    last_answers: float | None = None
    try:
        while True:
            scan_inbox()
            _drain_consolidation_requests()
            _drain_deep_search_jobs()
            said_build.keep_up()
            now = time.monotonic()
            if _reposcan_due(last_reposcan, now):
                _run_reposcan()
                last_reposcan = now
            if last_silence is None or now - last_silence >= silence_watch.CHECK_INTERVAL:
                silence_watch.check()
                last_silence = now
            if last_containers is None or now - last_containers >= container_watch.CHECK_INTERVAL:
                container_watch.check(now)
                last_containers = now
            if last_answers is None or now - last_answers >= answers.CHECK_INTERVAL:
                answers.collect()
                last_answers = now
            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        pass
    finally:
        observer.stop()
        observer.join()


def _failure(e: Exception) -> dict[str, str]:
    """What is stored of a job that failed: MCP and REST show it, the log has the whole error."""
    return {"error": f"{type(e).__name__}: {client_text(e)}"}


def _drain_consolidation_requests() -> None:
    """Run any on-demand consolidation request enqueued via web/MCP/CLI.

    This is the ONLY executor — the trigger surfaces just record intent; the
    host worker (here) has the GPU. A 'skipped' result (another run holds the
    advisory lock) is a success, not a failure — the intent is satisfied.
    """
    req_id = jobs.claim_pending_consolidation()
    if req_id is None:
        return
    logger.info("on-demand consolidation requested (row %s) — running", req_id)
    try:
        # Query-keyed eval dicts stay in the report META: never in the stored result
        # (kb_consolidate / the CLI / GET /api/consolidate) nor in journald.
        result = eval_cases.loggable(consolidate.main())
        jobs.finish_consolidation(req_id, result, ok=True)
        logger.info("on-demand consolidation row %s done: %s", req_id, result)
    except Exception as e:  # noqa: BLE001 — one bad run must not kill the watcher
        logger.exception("on-demand consolidation row %s failed", req_id)
        jobs.finish_consolidation(req_id, _failure(e), ok=False)


def _drain_deep_search_jobs() -> None:
    """Run any async deep-search job enqueued via kb_deep_search(wait=False).

    Like consolidation, the host worker is the ONLY executor — the MCP tool just
    records intent, and the worker (with the GPU) runs deepsearch.deep_search().
    This is explicit user-invoked LLM work, so it is Invariant-8-compliant; GPU
    courtesy (keep_alive) is honored inside deep_search via settings. One job per
    pass so the inbox/consolidation drains still make progress; a failure is
    recorded (status flip), never allowed to kill the watcher loop.
    """
    job = jobs.claim_pending_deep_search()
    if job is None:
        return
    logger.info("async deep-search job %s claimed — running", job["id"])
    params = job.get("params") or {}
    try:
        res = deep_search(
            job["question"], project=params.get("project"), save=params.get("save", True)
        )
        jobs.finish_deep_search(
            job["id"],
            {
                "item_id": res.item_id,
                "report": res.report,
                "queries": res.queries,
                "sources": res.sources,
            },
            ok=True,
        )
        logger.info("async deep-search job %s done: report item %s", job["id"], res.item_id)
    except Exception as e:  # noqa: BLE001 — one bad run must not kill the watcher
        logger.exception("async deep-search job %s failed", job["id"])
        jobs.finish_deep_search(job["id"], _failure(e), ok=False)


def _reposcan_due(last: float | None, now: float) -> bool:
    """Whether a repo docs scan is due.

    Runs once promptly at startup (``last is None``), then every
    REPOSCAN_INTERVAL. Using an elapsed comparison instead of a wall/monotonic
    mismatch means a host with < 24h uptime still gets its first scan (review
    finding: ``last=0.0`` vs ``time.monotonic()`` deferred it for ~a day).
    """
    if last is None:
        return True
    return now - last >= REPOSCAN_INTERVAL


def _run_reposcan() -> None:
    """Daily docs scan over KB_GIT_REPOS; never let a bad repo stop the loop."""
    try:
        summaries = reposcan.scan_all()
    except Exception:  # noqa: BLE001
        logger.exception("repo docs scan failed")
        return
    for s in summaries:
        more = f", {s.errors} not stored" if s.errors else ""
        more += f", {s.gone} gone, {s.back} back" if s.gone or s.back else ""
        logger.info(
            "reposcan %s: %s docs ingested%s (project=%s)", s.repo, s.saved, more, s.project
        )


if __name__ == "__main__":
    main()
