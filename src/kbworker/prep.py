"""kbworker.prep — extraction INPUT: job assembly, resume, batching.

Split from ``kbworker.consolidate`` (2026-08-04) — then the ratchet's worst file
at 1,276 lines: the pure "turn queue groups into context-sized extraction jobs"
machinery. The drain loop stays in ``consolidate``, which re-exports these names
so call sites and test monkeypatches keep resolving through its globals. Same
logger name as the parent on purpose: these lines have always appeared in
journald under ``kbworker.consolidate`` and grep recipes depend on that.
"""

from __future__ import annotations

import logging
from typing import Any

from kbcore import ingest_queue, session_copies
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.session_records import FEW_WORDS, SILENT_MAX_CHARS, chars_with_words
from kbworker import capacity_stats, sessions
from kbworker.cohort import _COHORT_STATS, _fail_group
from kbworker.drainstats import note_transcript
from kbworker.session_text import WindowTimes

# The budget and the cut live in kbworker.windows; call sites and tests look them up here.
from kbworker.windows import (  # noqa: F401
    EXTRACT_PROMPT_OVERHEAD_TOKENS,
    TOKENIZER_SAFETY,
    _fit_windows,
    _token_ceiling,
    window_budget_tokens,
)

logger = logging.getLogger("kbworker.consolidate")


def _warn_if_oversized(key: str, text: str, budget_tokens: int | None = None) -> bool:
    """TRIPWIRE: a job that Ollama will truncate must never be silent again.

    Measures REAL tokens (the byte estimate was the bug — dense content runs at
    1.2-2.1 bytes/token and sailed under a byte check while overflowing the
    context). After :func:`_fit_windows` this should never fire; it exists for
    whatever bypasses the split next.
    """
    from kbcore.chunk import count_tokens

    budget = window_budget_tokens() if budget_tokens is None else budget_tokens
    tokens = count_tokens(text)
    if tokens <= budget:
        return False
    logger.warning(
        "TRUNCATION RISK: job %r submits %d tokens (measured, cl100k) against the "
        "%d-token budget from num_ctx=%d — past num_ctx-1 Ollama cuts to ~num_ctx/2 "
        "and the SYSTEM PROMPT is what it drops first",
        key,
        tokens,
        budget,
        settings.kb_llm_num_ctx,
    )
    return True


def _resume_windows(row: dict[str, Any], windows: list[str]) -> tuple[set[int], int, int]:
    """``(windows already extracted, saved so far, rejected so far)`` for a group.

    Policy here, validation in :mod:`kbcore.queue_checkpoint`: the kill switch and
    the telemetry are the DRAIN's business, the match by text and the
    malformed-value handling are the store's. Empty on a single-window group
    (nothing to resume TO), and empty when no window has a banked text.
    """
    if not settings.kb_drain_window_checkpoint or len(windows) < 2:
        return set(), 0, 0
    done, saved, rejected, unmatched = ingest_queue.resume_windows(row.get("meta"), windows)
    if done:
        # .get(), not []: _assemble_jobs is also called directly (unit tests, an
        # owner-invoked run) where the stats dict was never primed, and a KeyError
        # here would fail a group that is extracting perfectly well.
        for stat, n in (("cohort_groups_resumed", 1), ("cohort_windows_resumed", len(done))):
            _COHORT_STATS[stat] = _COHORT_STATS.get(stat, 0) + n
    if done or unmatched:
        logger.warning(
            "resuming group %s: %d of %d window(s) already extracted on an earlier run and "
            "skipped (%d item(s) saved so far); %d banked window(s) match no text any more",
            row.get("id"),
            len(done),
            len(windows),
            saved,
            unmatched,
        )
    return done, saved, rejected


def _without_program_text(meta: dict[str, Any]) -> bool:
    """Whether the models read a group without the program's own sentences: as
    ``KB_PROGRAM_TEXT`` says, but a session that is half read goes on as it was begun. A
    finished window is known by its text alone, so after a change of the setting nearly all of
    them would be read again, and one such session took six hours."""
    begun = ingest_queue.window_checkpoint(meta) if settings.kb_drain_window_checkpoint else None
    return settings.kb_program_text if begun is None else begun.get("cut") is True


def group_windows(
    rows: list[dict[str, Any]], uri: str, *, for_drain: bool
) -> tuple[list[str], list[str], bool]:
    """The backlog needs the same cut as the drain, without dates or statistics."""
    row = rows[0]
    raw = "".join(r["content"] for r in rows)
    transcript, copied = uri.startswith("session:"), 0
    times = WindowTimes(rows) if for_drain else None
    if transcript:
        own = session_copies.own_text(raw, uri, kept=times.lines if times else None)
        raw, copied = own, len(raw) - len(own)
    cut = _without_program_text(row["meta"] or {})
    text = whole = sessions.assemble_text(
        raw, row["kind"], transcript=transcript, cut=cut, times=times
    )
    size = chars_with_words(raw) if for_drain and transcript else len(raw)
    if for_drain:
        if cut and len(text) < size * FEW_WORDS:
            # Is it silent, or were nearly all of its words the program's own sentences?
            whole = sessions.assemble_text(raw, row["kind"], transcript=transcript, cut=False)
        if transcript:
            of = {"copied_chars": copied, "chars_with_words": size}
            note_transcript(len(raw), len(text), len(rows), len(whole), **of)
    if not text.strip():
        if for_drain and size > SILENT_MAX_CHARS and not whole.strip():
            size = len(raw) / 1e6
            raise InvalidOperation(
                f"no words in {size:.1f} MB of transcript: has its format changed?"
            )
        return [], [], cut
    windows = _fit_windows(text)
    return windows, times.for_windows(text, windows) if times else [], cut


def _assemble_jobs(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One JOB per CONTEXT-SIZED WINDOW of each coalesced group's assembled text.

    COALESCED BY SESSION. The network path windows RAW JSONL at 900 KB while the
    local path assembles to text first, so the same session arrives as ~42x more
    rows over MCP/REST (measured: 114 MB of JSONL is 2.7 MB of conversation —
    350 rows vs 9 for a 300 MB session). Extracting each raw window separately
    spent the whole 200-row nightly budget on one session and fed the 14B mostly
    JSON scaffolding. Concatenating a session's rows and assembling ONCE restores
    the local path's behaviour. Row order is the hook's byte order (it submits
    sequential offsets), so plain concatenation reconstitutes the delta.

    RE-WINDOWED (2026-08-01), which is what ``ingest_queue.pending_groups``
    already promised and this function did not do: coalescing 350 raw rows into
    one job produced ONE prompt of megabytes, and Ollama silently truncated it to
    num_ctx/2 — dropping the system prompt with it. The assembled text is therefore
    cut by :func:`kbworker.windows._fit_windows`, at a budget derived from num_ctx,
    and each window becomes its own job.

    Every window of a group shares the group's ids and uri. Its cohort key stays
    unique so a batch cannot hand a job its neighbour's prefetch. The group's rows
    flip status ONCE, after the LAST window lands (``cohort._drain_job``), so a
    group is still all-or-nothing.

    The cohort phases and the ingest pass share this ONE assembly, so the text a
    judge saw is provably the text stored as the item's ``raw`` (it used to be
    assembled twice, in two places). Per-group isolation as everywhere else in
    the drain: a group that will not assemble is marked failed, never fatal.

    CHECKPOINTED (2026-08-10, owner decision). Windows a previous attempt already
    extracted are SKIPPED — no job is emitted — and their totals are restored into
    the shared state, so the final ``mark_group_extracted`` books the truth across
    every night the group took. Safe because a checkpointed window is one whose
    ``extract_and_ingest`` RETURNED: its items are stored, so re-running it only
    pays the 14B to produce duplicates that dedupe to nothing (Invariant 3). ROW
    FLIPS are untouched — still all-or-nothing — and only a window whose exact text
    is banked is skipped (:mod:`kbcore.queue_checkpoint`).
    """
    jobs: list[dict[str, Any]] = []
    for group in groups:
        rows = ingest_queue.pinned_rows(group, settings.kb_drain_window_checkpoint)
        row = rows[0]
        ids = [r["id"] for r in rows]
        try:
            meta = row["meta"] or {}
            # Who sent a text decides where its items may be filed (kbcore.project_router), so
            # one joined from several senders names none; each row keeps its own stamp.
            senders = {(r["meta"] or {}).get("submitted_by") for r in rows}
            sender = senders.pop() if len(senders) == 1 else None
            # group_uri, never raw meta: the SQL guards degenerates and btrims —
            # 'session:' is truthy, so `or` missed it (review #5 pipe-5).
            uri = group.get("group_uri") or f"queue:{row['kind']}:{row['id']}"
            windows, said_at, cut = group_windows(rows, uri, for_drain=True)
            if not windows:
                # Nobody said anything in this piece, so there is nothing to read. No job for
                # it: the reply to an empty text would pass for a model that is alive.
                ingest_queue.mark_group_extracted(ids, 0, 0, unread=True)
                continue
            resumed, saved, rejected = _resume_windows(row, windows)
            # ONE state per group, shared by its window jobs: the queue flip and
            # the failure taxonomy are group-wide, the extraction calls are not.
            state: dict[str, Any] = {
                "ids": ids,
                "capacity": capacity_stats.group(rows, len(windows)),
                # A resumed window is COMPLETED work: it decrements `left` and
                # restores its yield, so the group still flips exactly once, when
                # the last OUTSTANDING window lands.
                "left": len(windows) - len(resumed),
                "windows": len(windows),
                "saved": saved,
                "rejected": rejected,
                "done": False,
                # One hash per window done. A banked hash that matched nothing is left out.
                "windows_done": [ingest_queue.window_hash(windows[i]) for i in sorted(resumed)],
                # A single-window group has nothing to resume to, so checkpointing
                # it would be an UPDATE per drained note for no benefit.
                "checkpoint": bool(settings.kb_drain_window_checkpoint and len(windows) > 1),
                "cut": cut,
            }
            for i, window in enumerate(windows):
                if i in resumed:
                    continue  # extracted on an earlier run; its items are stored
                # Keyed off len(windows), never the emitted count, so a resumed
                # window keeps the same cohort key and detail it had last night.
                key = f"{group['uri']}#w{i}" if len(windows) > 1 else group["uri"]
                _warn_if_oversized(key, window)
                jobs.append(
                    {
                        "key": key,  # cohort key: unique per SUBMISSION
                        "group": state,  # shared: the queue rows flip once, together
                        "ids": ids,
                        "window": i,  # this window's index in the GROUP
                        "project": row["project"],
                        "uri": uri,
                        "branch": meta.get("branch"),
                        "text": window,
                        "window_tokens": capacity_stats.tokens(window),
                        # FIX 6 (audit 2026-07-26): a queued session/memory window
                        # anchors no FILE — repo/commit ride the item meta as
                        # provenance instead of a phantom {"path": "."} code_ref.
                        # Box identity (KB 19663) rides the same way.
                        "detail": {
                            "ingest_queue_id": row["id"],
                            "source": row["kind"],
                            **({"coalesced_rows": len(ids)} if len(ids) > 1 else {}),
                            **({"window": i, "windows": len(windows)} if len(windows) > 1 else {}),
                        },
                        "extra_meta": {
                            "said_at": said_at[i],
                            **sessions._session_provenance(meta.get("repo"), meta.get("commit")),
                            **({"submitted_by": sender} if sender else {}),
                        },
                    }
                )
        except Exception as e:  # noqa: BLE001 — one bad submission must not abort the drain
            logger.exception("assembling ingest_queue group %s failed", ids)
            _COHORT_STATS["content_failures"] = _COHORT_STATS.get("content_failures", 0) + 1
            _fail_group(ids, f"{type(e).__name__}: {e}", group["uri"])
    return jobs


def _batch_jobs(jobs: list[dict[str, Any]], cohort: int) -> list[list[dict[str, Any]]]:
    """Slice jobs into cohort batches, bounded by BOTH job count and total bytes.

    The count is the throughput bound (per-job cost is dominated by model loading,
    so jobs/hour is what sizes a cohort). The byte budget is purely an OOM GUARD:
    a cohort holds every job's assembled text in memory at once, so one unusually
    large transcript must not be able to make a full-sized cohort exhaust RAM.

    A job larger than the whole budget is still taken, ALONE. Skipping it would
    return an empty batch and the drain would make no progress — one oversized row
    would wedge the queue permanently, which is a worse failure than a big cohort.
    """
    budget = max(1, int(settings.kb_drain_cohort_bytes))
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    used = 0
    for job in jobs:
        size = len(job.get("text") or "")
        if current and (len(current) >= cohort or used + size > budget):
            batches.append(current)
            current, used = [], 0
        if not current and size > budget:
            logger.warning(
                "cohort: job %r is %.1f MB, over the %.1f MB budget — taken alone",
                job.get("key"),
                size / 1e6,
                budget / 1e6,
            )
        current.append(job)
        used += size
    if current:
        batches.append(current)
    return batches
