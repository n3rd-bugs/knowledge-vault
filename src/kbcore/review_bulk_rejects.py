"""kbcore.review_bulk_rejects — the owner's bulk path over the stored reject verdicts.

``kb review bulk --suggested-rejects`` archived its rows one by one: two items that named each
other as duplicate were both gone afterwards, and no command brought them back. The rows go
through the nightly's own parts now. :func:`kbcore.review_apply_dups.split_dups` keeps one item
of every duplicate cluster, and :func:`kbcore.review_apply._apply_one` writes the stamp that
``kb review undo-auto --batch`` reverses.

Three of the nightly's rails are left to the owner on purpose: the waiting time, and the
protection of items that were read lately or that sit in an open contradiction. The preview
says how many were read lately and names them first.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import NamedTuple

from kbcore import review_apply, review_apply_dups, review_rejects
from kbcore.review_apply_rails import Row
from kbcore.review_apply_rows import close_cluster_winner


class BulkPlan(NamedTuple):
    """What a run would do. Every listed row is in exactly one part."""

    retire: list[Row]  # a duplicate carries the item that stays in ``dup_of``
    winners: list[Row]  # the row's own item is the copy that stays: the row closes as a keep
    left_open: dict[str, int]  # why a row stays open -> how many
    titles: dict[int, tuple[str, str]]  # queue id -> (project, title), for the preview


class BulkResult(NamedTuple):
    archived: int
    folded: int
    kept: int
    failed: int  # raced by somebody else, or an error in the log; the row stays open


def plan(project: str | None = None, limit: int | None = None) -> BulkPlan:
    """Read-only: the open reject verdicts, split into what a run does with each. Items that
    were read lately come first."""
    listed = review_rejects.list_suggested_rejects(project=project, limit=limit)
    rows = [
        Row(r["queue_id"], r["item_id"], r["action"], r["dup_of"], None, r["accessed"])
        for r in listed
    ]
    # All open noise verdicts, not only the listed ones: with a limit the next run would archive
    # the item that this one folds a copy into.
    whole = project is None and limit is None
    everything = listed if whole else review_rejects.list_suggested_rejects()
    noise = {r["item_id"] for r in everything if r["action"] != "reject_duplicate"}
    titles = {r["queue_id"]: (r["project"], r["title"]) for r in listed}
    return split(rows, noise, titles)


def split(rows: list[Row], noise: set[int], titles: dict[int, tuple[str, str]]) -> BulkPlan:
    """What a run does with each of ``rows``. ``noise`` holds the items that are on their way
    out: no copy is folded into one of them. ``titles`` is only handed through."""
    return split_runs([rows], noise, titles)[0]


def split_runs(
    runs: list[list[Row]], noise: set[int], titles: dict[int, tuple[str, str]]
) -> list[BulkPlan]:
    """The same for several runs, one after the other. The copies are looked at together: each
    goes into the one note of its cluster that is still there after the last run."""
    dups = review_apply_dups.split_dups(
        [(r.qid, r.item_id, r.dup_of) for rows in runs for r in rows if _is_copy(r)]
    )
    return [_split(rows, noise, titles, dups) for rows in runs]


def _is_copy(row: Row) -> bool:
    return row.action == "reject_duplicate"


def _split(
    rows: list[Row],
    noise: set[int],
    titles: dict[int, tuple[str, str]],
    dups: review_apply_dups.DupSplit,
) -> BulkPlan:
    reasons = (
        ("the other copy is already gone", dups.dead),
        ("no usable other copy", dups.unresolvable),
        ("the other copy is in another project", dups.cross_project),
        ("linked as an alternative", dups.linked_alternative),
    )
    retire: list[Row] = []
    winners: list[Row] = []
    left: Counter[str] = Counter()
    for r in rows:
        if not _is_copy(r):
            retire.append(r)
        elif dups.retarget.get(r.qid) in noise:  # folded into it, both would be gone
            left["the other copy is itself rejected as noise"] += 1
        elif r.qid in dups.retarget:
            retire.append(r._replace(dup_of=dups.retarget[r.qid]))
        elif r.qid in dups.winners:
            winners.append(r)
        else:
            left[next(why for why, qids in reasons if r.qid in qids)] += 1
    retire.sort(key=lambda r: not r.accessed)  # stable: else oldest first
    return BulkPlan(retire, winners, dict(left), titles)


def applicable() -> int:
    """How many open reject verdicts a run would settle; the rest needs a look at the row."""
    todo = plan()
    return len(todo.retire) + len(todo.winners)


def new_batch() -> str:
    """The name of one run, for its stamps and for ``kb review undo-auto --batch``."""
    return datetime.now(UTC).isoformat()


def apply(todo: BulkPlan, batch: str, by: str = "owner bulk") -> BulkResult:
    """Carry out ``todo``, row by row, each change stamped with ``batch`` and ``by``.

    A verdict may have gone stale since the plan was made; ``_apply_one`` asks again for the
    row, its item and the copy that stays, and leaves the row open if one of them changed.
    """
    done: Counter[str] = Counter()
    for row in todo.retire:
        ok = review_apply._apply_one(row, 0, batch, by=by)
        done[row.action if ok else "failed"] += 1
    for row in todo.winners:
        done["kept" if close_cluster_winner(row.qid, batch=batch) else "failed"] += 1
    return BulkResult(done["reject_noise"], done["reject_duplicate"], done["kept"], done["failed"])
