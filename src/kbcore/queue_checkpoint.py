"""kbcore.queue_checkpoint — PER-WINDOW extraction checkpoints for the drain.

A coalesced group is extracted one CONTEXT-SIZED WINDOW at a time
(``kbworker.prep._assemble_jobs``) and its queue rows flip only when the LAST
window lands. The all-or-nothing flip is settled design and is NOT changed here:
row flips stay group-atomic, so a session can never half-land in the queue's
status accounting. What it used to also mean is that the EXTRACTION CALLS had no
memory — a group interrupted at window 9 of 12 (a failing window, the tail
reserve, the deadline) re-ran windows 1-8 the next night, whose items were
already durably stored and deduped to nothing on ``content_hash``.

Measured 2026-08-10 on three giant sessions (acme 269 rows/116 MB at
deferrals=6, plantdb 59/52 MB, weird-rtos 10/8 MB): ~8 GPU-hours a night re-mining
knowledge the KB already held, then the same failing window, then the whole group
deferred again. The night before this landed: 7.9 h of drain, 0 rows drained, 0
items saved. Owner decision 2026-08-10 — give the extraction calls a memory.

WHAT IS STORED, AND WHY IT IS NOT KNOWLEDGE. One additive JSONB key on the
group's FIRST row (``meta->'extract_checkpoint'``): a short hash of the text of every
window that succeeded, the running saved/rejected totals, and the newest row the
windows were cut from. No migration, no new table, no content — it is bookkeeping
ABOUT work that is already stored, so losing it costs a re-extraction and nothing else.

THE HASH OF THE TEXT IS THE SAFETY PROPERTY. A window is skipped only if its exact
text is banked, so skipping is never a guess: a window that changed or was cut
elsewhere (a late chunk, another num_ctx, another splitter) has another hash and is
read. A session that only grew keeps its earlier windows, and those stay banked.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from psycopg.types.json import Jsonb

from kbcore.db import transaction

# The single JSONB key this feature owns. Everything else already riding on a
# row's meta (repo/branch/commit/redactions/source_uri) must survive untouched,
# which is why every write below is a MERGE and never an overwrite.
CHECKPOINT_KEY = "extract_checkpoint"
# The form of the stored value. Another number, or none (window indices under one hash
# of the whole group), counts as no checkpoint.
CHECKPOINT_VERSION = 2
_WINDOW_HASH = re.compile(r"[0-9a-f]{16}")

# The jsonb slice of the EXISTING row that enqueue's ON CONFLICT re-arm merges
# over the fresh EXCLUDED.meta (review #4 P2). ``meta = EXCLUDED.meta`` wiped a
# banked checkpoint on IDENTICAL resubmission — the one case (same bytes, so
# likely the same assembled text) where the banked windows are MOST likely to still
# match and be spared. jsonb_strip_nulls collapses the
# no-checkpoint case to '{}', a no-op merge, so fresh rows are untouched; a
# window that DID change has another hash and is read as always.
# ``queue_repair.requeue_failed`` preserves this key for the same reason;
# ``requeue_extracted`` deliberately clears it (re-mining is the point there).
# Wave S (V2-m5): the row's flush telemetry (``flush``, ``overlap`` — the
# first-seen stamps of this chunk) rides the same fragment across a legitimate
# same-project re-arm, so a resubmission cannot wipe what the fleet weekly reads.
CHECKPOINT_PRESERVE_SQL = (
    f"jsonb_strip_nulls(jsonb_build_object('{CHECKPOINT_KEY}', "
    f"ingest_queue.meta -> '{CHECKPOINT_KEY}', "
    "'flush', ingest_queue.meta -> 'flush', "
    "'overlap', ingest_queue.meta -> 'overlap'))"
)


def window_hash(text: str) -> str:
    """The name a landed window is banked under: 16 hex digits of its text's sha256."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def save_window_checkpoint(
    queue_id: int,
    *,
    done: list[str],
    saved: int,
    rejected: int,
    upto_id: int | None = None,
    ids: Sequence[int] = (),
    cut: bool = False,
) -> None:
    """Record which windows of a multi-window group are already extracted.

    Written on the group's FIRST row after EACH successful window — one cheap
    UPDATE against a multi-minute extraction call — because the thing it protects
    against is precisely a run that ENDS part-way through a group. Batching it to
    the end would checkpoint only groups that never needed one.

    ``done`` holds one :func:`window_hash` per landed window, so its length is the
    number of windows done (two windows with the same text stand in it twice).

    ``saved``/``rejected`` are the group's RUNNING totals, so a group finished
    across two nights still books truthful numbers in
    :func:`kbcore.ingest_queue.mark_group_extracted` instead of reporting only
    the last night's share.

    Merged with ``||``: the drain does not own this row's meta, and a checkpoint
    that clobbered ``source_uri`` would break the grouping key it depends on.

    ``ids`` are all rows of the group. A window that landed starts their ``attempts`` and
    ``deferrals`` again, so both caps count nights in a row WITHOUT a step forward. Otherwise
    three bad replies on three nights, each to another text, give up a session with most of it
    unread. A text that nobody can read still ends it: all the others are read and banked before
    the group fails, so every later night has only that one and lands nothing. A row that was
    given up stays so. The others wait again as one group: those that had failed the night
    before are 'pending' like the ones that joined since, or a run that is cut off here would
    leave the second run of the same day only the new ones, cut from another place.

    ``cut``: the windows were read without the program's own sentences (``KB_PROGRAM_TEXT``),
    and the rest of the group is read in the same form (:mod:`kbworker.prep`).
    """
    from kbcore.ingest_queue import MAX_ATTEMPTS  # lazy: that module imports this one

    payload: dict[str, Any] = {
        "v": CHECKPOINT_VERSION,
        "done": list(done),
        "saved": int(saved),
        "rejected": int(rejected),
        "at": datetime.now(UTC).isoformat(),  # kbcore.extraction_stats counts by it
    }
    if upto_id is not None:
        # KB 57972: the newest row the windows were cut from (see :func:`pinned_rows`).
        payload["upto_id"] = int(upto_id)
    if cut:
        payload["cut"] = True
    with transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET meta = coalesce(meta, '{}'::jsonb) || %(patch)s "
            "WHERE id = %(id)s",
            {"patch": Jsonb({CHECKPOINT_KEY: payload}), "id": queue_id},
        )
        conn.execute(
            "UPDATE ingest_queue SET attempts = 0, deferrals = 0, "
            "status = CASE WHEN status = 'failed' THEN 'pending' ELSE status END "
            "WHERE id = ANY(%s) AND attempts < %s "
            "AND (attempts > 0 OR deferrals > 0 OR status = 'failed')",
            (list(ids), MAX_ATTEMPTS),
        )


def window_checkpoint(meta: Any) -> dict[str, Any] | None:
    """The valid checkpoint riding on a group's first-row ``meta``, or ``None``.

    A READ, not a query: ``ingest_queue.pending_groups`` already hands the drain
    every row's ``meta``, so resuming costs no extra round trip. A value in another form,
    or with one entry that is not a window hash, is treated as absent — it must degrade
    to a full re-extraction, never to an exception inside the drain, where the group's
    exception handler would mark perfectly good content 'failed'.
    """
    cp = meta.get(CHECKPOINT_KEY) if isinstance(meta, dict) else None
    if not isinstance(cp, dict) or cp.get("v") != CHECKPOINT_VERSION:
        return None
    done = cp.get("done")
    if not isinstance(done, list):
        return None
    if not all(isinstance(h, str) and _WINDOW_HASH.fullmatch(h) for h in done):
        return None
    return cp


class Resume(NamedTuple):
    """What a checkpoint is worth for the windows of this run."""

    done: set[int]  # indices of the windows whose text is banked
    saved: int
    rejected: int
    unmatched: int  # banked hashes that no window of this run has


def resume_windows(meta: Any, windows: list[str]) -> Resume:
    """Which of ``windows`` an earlier run already extracted, and its totals.

    A returned index is a window whose exact text went through ``extract_and_ingest``
    and RETURNED: its items are durably stored, so re-running it is pure waste (it
    would dedupe to nothing on ``content_hash``, Invariant 3). That holds for every
    window with that text, so two equal windows are both done once one is banked.

    EVERY window done is treated as NO checkpoint. That state means a crash
    between the last checkpoint write and ``mark_group_extracted``; honouring it
    would emit a group with zero jobs, whose rows would then never flip — the
    group would sit 'pending' forever. Re-extracting is idempotent and rare.
    """
    cp = window_checkpoint(meta)
    if cp is None:
        return Resume(set(), 0, 0, 0)
    banked = set(cp["done"])
    hashes = [window_hash(w) for w in windows]
    done = {i for i, h in enumerate(hashes) if h in banked}
    unmatched = len(banked - set(hashes))
    if not done or len(done) == len(windows):
        return Resume(set(), 0, 0, unmatched)
    saved = cp["saved"] if isinstance(cp.get("saved"), int) else 0
    rejected = cp["rejected"] if isinstance(cp.get("rejected"), int) else 0
    return Resume(done, saved, rejected, unmatched)


def pinned_rows(group: dict[str, Any], enabled: bool = True) -> list[dict[str, Any]]:
    """An OVERDUE group's rows, cut back to the row set its checkpoint was cut from.

    KB 57972: an overdue group is a session still being written, so by the next run
    an interrupted one has always gained rows. It drains one piece at a time: rows past
    ``upto_id`` stay 'pending' (the flip is by id) and are the next piece, or a session
    that grows every day would never be finished. The window hashes are still the safety
    check: a pinned row whose text moved is read again. A quiet group (it is complete, and
    its banked windows are skipped wherever the text did not change), a checkpoint without
    ``upto_id``, or the kill switch (``enabled=False``) leaves the rows exactly as fetched.
    Never raises on a malformed ``meta``: the drain calls this outside its per-group isolation.
    """
    rows = group["rows"]
    meta = rows[0].get("meta") if enabled and group.get("overdue") else None
    cp = window_checkpoint(meta)
    upto = cp.get("upto_id") if cp else None
    if not isinstance(upto, int) or isinstance(upto, bool):
        return rows
    return [r for r in rows if r["id"] <= upto] or rows
