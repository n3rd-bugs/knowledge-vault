"""kbworker.sessions — grounded session-transcript extraction, checkpointed (§7.2).

``ingest_session`` reads new bytes of a Claude Code ``.jsonl`` transcript from
the last checkpoint, assembles the new user/assistant text, runs the extractor
(kbcore.llm), and ingests only items whose ``quote`` is a verbatim substring of
that text (SEC-3/ARCH-2 — near-miss quotes get one fuzzy-relocation attempt via
kbcore.quote_repair, everything else is dropped and counted). Survivors are
``trust='unverified'`` and land in the review queue (Verdict V4). All SQL is in
kbcore; this module only orchestrates (Invariant 2).

Split 2026-12-22 (mechanical, nothing changed): the text assembly lives in
:mod:`kbworker.session_text`, the quote gate and minting in
:mod:`kbworker.session_mint`, the extraction orchestration in
:mod:`kbworker.session_extract`. Every name is re-imported at the bottom, so
``sessions.<name>`` still resolves for callers, tests and monkeypatches.
"""

from __future__ import annotations

# Re-export the original module imports for existing callers.
# ruff: noqa: F401
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kbcore import extract_hygiene, llm, scope, scrub_amounts
from kbcore.checkpoints import get_checkpoint, set_checkpoint
from kbcore.config import settings
from kbcore.db import transaction
from kbcore.errors import InvalidOperation
from kbcore.extract_hygiene import Hygiene
from kbcore.ingest import ingest_in
from kbcore.locks import session_lock
from kbcore.models import ITEM_TYPES, SessionSummary
from kbcore.quote_modality import is_aspirational
from kbcore.quote_repair import find_span
from kbcore.review import queue_review_in
from kbcore.scrub import scrub
from kbcore.session_records import SILENT_MAX_CHARS, chars_with_words
from kbcore.unicode_safe import clean

if TYPE_CHECKING:  # kbworker.judging imports kbcore only — no runtime cycle either way
    from kbworker.judging import EnsemblePlan

logger = logging.getLogger("kbworker.sessions")

# Transcript roles we keep; tool machinery and system noise are skipped.
_KEEP_ROLES = frozenset({"user", "assistant"})

# Large-session flushing: per-queue-row window (under ingest_queue's 1 MB row
# cap) and a total-delta ceiling. 1 GB ≈ 1,200 windows — drained at
# QUEUE_BATCH/night by consolidation, a natural throttle on extraction cost.
QUEUE_WINDOW_BYTES = 900_000
MAX_DELTA_BYTES = 1_073_741_824  # 1 GB


def ingest_session(
    path: str | Path,
    project: str,
    repo: str | None = None,
    branch: str | None = None,
    commit: str | None = None,
    queue: bool = False,
) -> SessionSummary:
    """Extract and ingest new knowledge from a transcript window. Idempotent.

    Serialized per transcript across processes, reads from the checkpointed byte
    offset up to the last COMPLETE line, validates quote-grounding, ingests
    survivors as unverified session items (each atomically queued for review),
    and advances the checkpoint only after successful processing.

    With ``queue=True`` the transcript window is instead ENQUEUED for the nightly
    drain (no GPU / 14B at call time) — the courtesy path for a PreCompact hook
    that must return instantly (Invariant 8). The checkpoint still advances, so
    each compaction enqueues only its new delta.
    """
    abs_path = Path(path).expanduser().resolve()
    key = str(abs_path)

    if not abs_path.exists():
        return SessionSummary(path=str(path), project=project, offset=get_checkpoint(key))

    # Hold the cross-process lock for the whole read→extract→ingest→checkpoint.
    with session_lock(key):
        offset = get_checkpoint(key)
        size = abs_path.stat().st_size
        if size < offset:
            # Transcript rotated/truncated below the checkpoint — reprocess from
            # the start rather than wedging forever on an empty read.
            logger.warning(
                "transcript %s shrank (%d < %d); reprocessing from start", abs_path, size, offset
            )
            offset = 0

        with abs_path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read()

        # Consume only up to the last COMPLETE line so a half-written trailing
        # line is re-read (never lost) once the writer finishes it.
        consumed = data.rfind(b"\n") + 1
        if consumed == 0:
            return SessionSummary(path=str(path), project=project, offset=offset)
        chunk = data[:consumed]
        new_offset = offset + consumed
        chunk = scrub_amounts.from_bytes(project, chunk)

        times = WindowTimes()
        transcript_text = assemble_transcript(chunk, times=times)
        if not transcript_text.strip():
            size = chars_with_words(chunk.decode("utf-8", "replace"))
            if size > SILENT_MAX_CHARS and not assemble_transcript(chunk, cut=False).strip():
                # The words are there, only not where they used to be: do not step over them.
                size = len(chunk) / 1e6
                raise InvalidOperation(
                    f"no words in {size:.1f} MB of {abs_path.name}: has the format changed?"
                )
            set_checkpoint(key, new_offset)
            return SessionSummary(path=str(path), project=project, offset=new_offset)

        # uri keyed by the canonical abs_path + consumed range so a relative and
        # an absolute invocation (or a retry) produce identical dedupe keys.
        uri = f"{key}:{offset}-{new_offset}"

        # Courtesy path: enqueue the delta for the nightly drain instead of running
        # the 14B now. Large-session support (owner request, up to 1 GB): the delta
        # is split into per-row windows under the queue's 1 MB cap — each window is
        # its own queue row (extracted independently by the nightly drain), so big
        # sessions no longer wedge the checkpoint on the cap. Advance the
        # checkpoint only after ALL windows enqueued.
        if queue:
            from kbcore import ingest_queue

            windows = _text_windows(transcript_text, QUEUE_WINDOW_BYTES)
            saved = 0
            for i, win in enumerate(windows):
                if not win.strip():
                    continue  # a whitespace-only window carries no knowledge
                part = f"#p{i}" if len(windows) > 1 else ""
                res = ingest_queue.enqueue(
                    project,
                    win,
                    kind="session",
                    repo=repo,
                    branch=branch,
                    commit=commit,
                    source_uri=f"{uri}{part}",
                    allow_reserved=True,  # trusted local flush may target kb-system
                )
                if res.id is not None:
                    saved += 1
            set_checkpoint(key, new_offset)
            return SessionSummary(
                path=str(path),
                project=project,
                saved=saved,
                rejected=0,
                offset=new_offset,
            )

        saved, rejected = read_windows(
            transcript_text,
            project,
            uri,
            times=times,
            code_ref=None,  # FIX 6: a session window anchors no FILE (_session_provenance)
            branch=branch,
            extra_detail={"offset_range": f"{offset}-{new_offset}"},
            extra_meta={
                **_session_provenance(repo, commit),
                "submitted_by": scope.current().name,  # as the queue stamps it
            },
        )
        set_checkpoint(key, new_offset)
        return SessionSummary(
            path=str(path), project=project, saved=saved, rejected=rejected, offset=new_offset
        )


from kbworker.session_extract import (  # noqa: E402, F401
    extract_and_ingest,
    ingest_ensemble_report,
    read_windows,
)
from kbworker.session_mint import (  # noqa: E402, F401
    MAX_GATE_REASONS,
    _ingest_and_queue,
    _mint_entries,
    _record_reason,
    gate_quotes,
)
from kbworker.session_text import (  # noqa: E402, F401
    WindowTimes,
    _hard_split,
    _message_text,
    _mostly_jsonl,
    _session_provenance,
    _text_windows,
    assemble_text,
    assemble_transcript,
)
