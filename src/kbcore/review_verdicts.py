"""kbcore.review_verdicts — what a strong model said about a batch of notes (§7.4).

:mod:`kbcore.review_batch` wrote the text, the owner let Claude Code or Codex read it, and the
answer comes back: :mod:`kbcore.review_answer` reads its lines, :func:`plan` says what they would
do, and :func:`apply` does it with the parts of the owner's bulk run, each change stamped with
the code of the batch. ``kb review undo-auto --batch CODE`` takes all of it back.

==================  ==============================================================
``keep``            the row closes (``batch_kept``); the note stays unverified
``noise wrong old`` the note is archived; the word and the reason stay on its row
``dup a``           the note is folded into the near note ``a``
``confirm``         the row stays open and waits for the owner's yes, at most five
==================  ==============================================================

No word confirms a note: only the owner does (Invariant 10). An answer is the text of a model
that read stored data, so it can only choose among these words. One that throws out most of what
a person or an earlier batch had kept is refused as a whole.

This does not take the lock of the nightly pass, as the bulk run does: at the weekend the pass
holds it until Sunday afternoon, which is when the owner has tokens left. The two do not want the
same rows (:func:`kbcore.review_batch.waiting` leaves out what the night closes by itself), and
each row is asked again in the statement that claims it.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Set
from datetime import UTC, datetime
from typing import Any, NamedTuple

from psycopg.types.json import Jsonb

from kbcore import read_mask, review, review_batch, review_rejects, review_triage, scope
from kbcore.db import transaction
from kbcore.errors import InvalidOperation
from kbcore.review_answer import Answer, Asked, Said, judge
from kbcore.review_apply_rails import APPLIED_STATUS, Row, contested_items
from kbcore.review_apply_rows import close_kept
from kbcore.review_bulk_rejects import BulkPlan, split_runs
from kbcore.review_bulk_rejects import apply as carry_out

OUT = ("noise", "wrong", "old")
CONFIRM_MAX = 5
#: An answer is refused when it throws out this share of what a person or an earlier batch had
#: kept, and at least so many of those notes. What one strong model keeps, another throws out in
#: 7 to 30 of 100 cases; one that reads nothing does so in 75.
GATE_SHARE, GATE_MIN = 0.70, 3
#: Of 14 such notes a reader that reads nothing throws out nine or fewer in one of four batches, so
#: it is not refused there. From this share on the report asks the owner to look.
DOUBT_SHARE = 0.50
CHECK_FIRST = "Look at the preview first."


class Sorted(NamedTuple):
    """The verdicts of an answer by what they ask for, before copies are looked at."""

    answer: Answer
    by: str
    known: review_batch.Known
    said: dict[int, Said]  # by queue id, the rows with a known answer included
    go: list[Row]
    keep: list[int]
    confirm: list[int]
    cut_off: list[int]
    untouched: Counter[str]


class Plan(NamedTuple):
    code: str
    by: str  # the model that judged
    check: str
    said: dict[int, Said]  # by queue id, the rows with a known answer included
    go: BulkPlan
    keep: list[int]
    confirm: list[int]
    cut_off: list[int]  # their note went in an earlier run, which did not get to the row
    untouched: dict[str, int]  # why nothing is done with a row -> how many
    shown: dict[int, int]  # queue id -> places in the 30 days before the batch
    items: dict[int, int]  # queue id -> its note
    places: int
    known: review_batch.Known


# --- what it would do ----------------------------------------------------------


def plan(answer: Answer, by: str) -> Plan:
    """What the answer of the model ``by`` would do, read-only. Refuses it when the reader threw
    out too much of what was kept before: then the rest is not worth more."""
    return plan_together([sort_out(answer, by)])[0]


def sort_out(answer: Answer, by: str) -> Sorted:
    """The verdicts of one answer by what they ask for. Refuses it as :func:`plan` does."""
    by, known = judge(by), _known(answer)
    said: dict[int, Said] = {}
    go: list[Row] = []
    keep: list[int] = []
    confirm: list[int] = []
    cut_off: list[int] = []
    untouched: Counter[str] = Counter()
    contested = contested_items()
    for n, asked in sorted(answer.rows.items()):
        verdict = answer.said.get(n)
        if "expect" in asked.stamp:
            if verdict and _stands(asked):
                said[asked.qid] = verdict
            continue
        ours = asked.closed_by.get("batch") == answer.code
        if ours and asked.resolved:
            continue  # by an earlier run of this answer, which was cut off later
        if ours and asked.status == APPLIED_STATUS.get(str(asked.closed_by.get("action"))):
            cut_off.append(asked.qid)
        elif why := _why_not(asked, verdict, answer.unusable.get(n), contested):
            untouched[why] += 1
        else:
            if verdict.word == "confirm" and len(confirm) == CONFIRM_MAX:
                verdict = verdict._replace(word="keep")
            said[asked.qid] = verdict
            if verdict.word in ("keep", "confirm"):
                (keep if verdict.word == "keep" else confirm).append(asked.qid)
            else:
                action = "reject_noise" if verdict.word in OUT else "reject_duplicate"
                read = asked.stamp["shown"] > 0
                go.append(Row(asked.qid, asked.item_id, action, verdict.same_as, None, read))
    return Sorted(answer, by, known, said, go, keep, confirm, cut_off, untouched)


def check_word(answer: Answer, by: str) -> str:
    """It stands for the answer and not for what is left to do: after a cut that is less."""
    checked = json.dumps([answer.code, by, sorted(answer.said.items())])
    return hashlib.sha256(checked.encode()).hexdigest()[:8]


def plan_together(answers: list[Sorted], gone: Set[int] = frozenset()) -> list[Plan]:
    """What these answers do, each with its own plan, carried out in this order. Which notes stay
    is settled over all of them: what one answer takes out is no home for a copy in another, nor
    is a note in ``gone``, and a row that is in two answers belongs to the first."""
    seen: set[int] = set()
    answers = [_without(each, seen) for each in answers]
    rows = {asked.qid: asked for each in answers for asked in each.answer.rows.values()}
    going = [row for each in answers for row in each.go]
    titles = {row.qid: (rows[row.qid].project, rows[row.qid].title) for row in going}
    stay = {rows[qid].item_id for each in answers for qid in each.keep + each.confirm}
    out = _on_their_way_out(going, stay) | gone
    split = split_runs([each.go for each in answers], out, titles)
    return [_plan(each, todo) for each, todo in zip(answers, split, strict=True)]


def _without(each: Sorted, seen: set[int]) -> Sorted:
    """The answer without the rows that an earlier one settles; its own are added to ``seen``."""
    mine = {row.qid for row in each.go} | {*each.keep, *each.confirm}
    twice = mine & seen
    seen |= mine
    if not twice:
        return each
    return each._replace(
        said={qid: said for qid, said in each.said.items() if qid not in twice},
        go=[row for row in each.go if row.qid not in twice],
        keep=[qid for qid in each.keep if qid not in twice],
        confirm=[qid for qid in each.confirm if qid not in twice],
        untouched=each.untouched + Counter({"also in an earlier batch": len(twice)}),
    )


def _plan(each: Sorted, todo: BulkPlan) -> Plan:
    answer, by = each.answer, each.by
    rows = {asked.qid: asked for asked in answer.rows.values()}
    mine = {row.qid: todo.titles[row.qid] for row in each.go}
    return Plan(
        code=answer.code,
        by=by,
        check=check_word(answer, by),
        said=each.said,
        go=todo._replace(titles=read_mask.hidden(mine)),
        keep=each.keep,
        confirm=each.confirm,
        cut_off=each.cut_off,
        untouched=dict(each.untouched + Counter(todo.left_open)),
        shown={qid: asked.stamp.get("shown", 0) for qid, asked in rows.items()},
        items={qid: asked.item_id for qid, asked in rows.items()},
        places=max(asked.stamp["places"] for asked in rows.values()),
        known=each.known,
    )


def _known(answer: Answer) -> review_batch.Known:
    """How the reader did on the rows whose answer is known."""
    agree: dict[tuple[str, str], list[bool]] = defaultdict(list)
    for n, asked in answer.rows.items():
        if "expect" in asked.stamp and n in answer.said and _stands(asked):
            gone, expect = answer.said[n].word not in ("keep", "confirm"), asked.stamp["expect"]
            agree[asked.stamp["judge"], expect].append(gone == (expect == "gone"))
    known = {key: (sum(answers), len(answers)) for key, answers in agree.items()}
    kept, of = agreement(known, "keep")
    thrown = of - kept
    if thrown >= GATE_MIN and thrown / of >= GATE_SHARE:
        why = "A stronger model may do better"
        if (review_batch.BATCH, "keep") in known:
            why += "; if not, the earlier batch may have kept too much (kb review batches)"
        raise InvalidOperation(
            f"refused, nothing is changed: the reader threw out {thrown} of {of} notes that a "
            f"person or an earlier batch had kept. {why}"
        )
    return known


def agreement(known: review_batch.Known, expect: str) -> tuple[int, int]:
    """How often the reader agreed with a person or an earlier batch, of how many."""
    sure = [
        known.get((judge, expect), (0, 0)) for judge in (review_batch.PERSON, review_batch.BATCH)
    ]
    return sum(same for same, _of in sure), sum(of for _same, of in sure)


def _stands(asked: Asked) -> bool:
    """Whether the known answer of a row still holds. Until the verdicts come, somebody can have
    taken back the batch that it is from, or changed the note."""
    return asked.resolved and (asked.status == "active") == (asked.stamp["expect"] == "keep")


def _why_not(
    asked: Asked, verdict: Said | None, unusable: str | None, contested: set[int]
) -> str | None:
    """Why nothing is done with a row; None: something is."""
    if asked.resolved or asked.status != "active" or asked.trust != "unverified":
        return "settled by somebody else meanwhile"
    if verdict is None:
        return unusable or "no answer"
    return "in an open contradiction" if asked.item_id in contested else None


def _on_their_way_out(go: list[Row], stay: set[int]) -> set[int]:
    """The items that no copy may be folded into: this batch takes them out, or an open verdict
    of the local model asks for it and the batch does not say that they stay."""
    suggested = review_rejects.list_suggested_rejects()
    noise = {r["item_id"] for r in suggested if r["action"] != "reject_duplicate"}
    return (noise - stay) | {r.item_id for r in go if r.action == "reject_noise"}


# --- doing it ------------------------------------------------------------------


def apply(todo: Plan) -> int:
    """Carry it out; returns how many rows somebody else changed at the same time. After a cut
    the same call, with a new plan, goes on where it stopped."""
    scope.require_owner("a review batch")
    name = f"batch: {todo.by}"
    verdicts = {qid: _stamp(said, todo.by) for qid, said in todo.said.items()}
    with transaction() as conn:
        review_batch.stamp_rows(conn, todo.code, verdicts)
    for qid in todo.cut_off:
        review.resolve_review(qid)
    raced = carry_out(todo.go, todo.code, by=name).failed
    raced += sum(not close_kept(qid, todo.code, name) for qid in todo.keep)
    raced += sum(not _ask_the_owner(todo, qid) for qid in todo.confirm)
    done = {"done": datetime.now(UTC).isoformat()}
    with transaction() as conn:
        review_batch.stamp_rows(conn, todo.code, dict.fromkeys(todo.shown, done))
    return raced


def _stamp(said: Said, by: str) -> dict[str, Any]:
    stamp: dict[str, Any] = {"verdict": said.word, "why": said.why, "by": by}
    return {**stamp, "same_as": said.same_as} if said.same_as else stamp


def _ask_the_owner(todo: Plan, qid: int) -> bool:
    """Leave the row open and mark it as worth a yes. The stored "keep" stands in the place of
    an older verdict of the local model, which the night could carry out one day."""
    why = todo.said[qid].why
    verdict = {"action": "keep", "dup_of": None, "rationale": why, "batch": todo.code}
    if not review_triage.store_triage(qid, verdict, model=todo.by):
        return False
    at = datetime.now(UTC).isoformat()
    mark = {"at": at, "by": todo.by, "why": why, "batch": todo.code}
    with transaction() as conn:
        row = conn.execute(
            "UPDATE review_queue SET detail = detail || %s WHERE id = %s AND NOT resolved "
            "RETURNING id",
            (Jsonb({"confirm": mark}), qid),
        ).fetchone()
    return row is not None
