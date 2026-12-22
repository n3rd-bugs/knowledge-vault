"""kbcore.review_bulk_rejects — the owner's bulk path over the stored reject verdicts.

``kb review bulk --suggested-rejects`` archived its rows one by one: two items that named each
other as duplicate were both gone afterwards, and no command brought them back. The rows go
through the nightly's own parts now. :func:`kbcore.review_apply_dups.split_dups` keeps one item
of every duplicate cluster, and :func:`kbcore.review_apply._apply_one` writes the stamp that
``kb review undo-auto`` reverses.

Two of the nightly's rails are left to the owner on purpose: the waiting time, and the
protection of items that were read lately. The preview says which items those are.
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
    started_at: datetime  # what ``kb review undo-auto --since`` takes


def plan(project: str | None = None, limit: int | None = None) -> BulkPlan:
    """Read-only: the open reject verdicts, split into what a run does with each."""
    listed = review_rejects.list_suggested_rejects(project=project, limit=limit)
    rows = [
        Row(r["queue_id"], r["item_id"], r["action"], r["dup_of"], None, r["accessed"])
        for r in listed
    ]
    split = review_apply_dups.split_dups(
        [(r.qid, r.item_id, r.dup_of) for r in rows if r.action == "reject_duplicate"]
    )
    reasons = (
        ("the other copy is already gone", split.dead),
        ("no usable other copy", split.unresolvable),
        ("the other copy is in another project", split.cross_project),
        ("linked as an alternative", split.linked_alternative),
    )
    retire: list[Row] = []
    winners: list[Row] = []
    left: Counter[str] = Counter()
    for r in rows:
        if r.action != "reject_duplicate":
            retire.append(r)
        elif r.qid in split.retarget:
            retire.append(r._replace(dup_of=split.retarget[r.qid]))
        elif r.qid in split.winners:
            winners.append(r)
        else:
            left[next(why for why, qids in reasons if r.qid in qids)] += 1
    titles = {r["queue_id"]: (r["project"], r["title"]) for r in listed}
    return BulkPlan(retire, winners, dict(left), titles)


def apply(todo: BulkPlan) -> BulkResult:
    """Carry out ``todo``, row by row, each change stamped for ``kb review undo-auto``.

    A verdict may have gone stale since the plan was made; ``_apply_one`` asks again for the
    row, its item and the copy that stays, and leaves the row open if one of them changed.
    """
    started = datetime.now(UTC)
    done: Counter[str] = Counter()
    for row in todo.retire:
        ok = review_apply._apply_one(row, 0, started.isoformat(), by="owner bulk")
        done[row.action if ok else "failed"] += 1
    for row in todo.winners:
        done["kept" if close_cluster_winner(row.qid) else "failed"] += 1
    return BulkResult(
        done["reject_noise"], done["reject_duplicate"], done["kept"], done["failed"], started
    )
