"""kbcore.review_pairs_plan — what the verdicts on conflicting notes would do, read-only
(:mod:`kbcore.review_pairs`).

A note can stand in many pairs, so the pairs of all batches of a go are settled together:

- It goes once, for the first note that holds against it. Its other pairs close with it.
- A note may hold against one and lose against another. Then both go, and the first of them goes
  first (:func:`in_order`): each is replaced by the note that its reader named.
- Verdicts that lead round in a circle are left alone, all of them.

Some notes do not go, whatever the reader says. One that was saved with the owner's key, confirmed
or brought back is theirs: the preview names it, and nothing more. A document of a repository is
corrected in its file. A note that was longer than what its reader saw stays, and so does one
that began after the note that holds.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Set
from datetime import datetime
from typing import NamedTuple

from kbcore import read_mask, review_batch, review_verdicts
from kbcore.db import connect
from kbcore.errors import InvalidOperation
from kbcore.review_answer import Answer, Said, judge
from kbcore.triage_sql import sql_brought_back

ELSEWHERE = "one of the two goes in another pair, so nothing is left to ask"
YOURS = "the note that would go was saved with your key, confirmed or brought back"
DOCUMENT = "the note that would go is a document of a repository"
CUT = "its reader saw only the beginning of the note that would go"
DATES = "the note that holds began before the one that would go"
CIRCLE = "three or more pairs lead round in a circle"
TOO_LATE = "settled by somebody else meanwhile"


class Going(NamedTuple):
    """A verdict that takes one note of a pair out."""

    qid: int
    keep: int
    retire: int


class Plan(NamedTuple):
    """What the answer about one batch would do, beside the others of the go."""

    code: str
    by: str  # the model that judged
    check: str
    said: dict[int, Said]  # by queue id: every verdict, also one that changes nothing
    go: list[Going]
    both: list[int]
    left: dict[int, str]  # what stays open or closes with another pair, and why
    doubted: list[tuple[Going, str]]  # a note that stays, and why (:func:`_why_it_stays`)
    holds: set[int]  # the notes that a verdict spoke for and that are still there afterwards
    pairs: dict[int, tuple[int, int]]
    shown: dict[int, dict[int, int]]  # queue id -> places of each note in the last 30 days
    notes: dict[int, tuple[str, str]]  # item -> its project and title


class _Note(NamedTuple):
    active: bool
    confirmed: bool
    brought_back: bool
    document: bool
    went_in_a_pair: bool
    since: datetime | None  # the beginning of its validity, if somebody gave one
    project: str
    title: str


def is_one(answer: Answer) -> bool:
    """Whether the answer is about a batch of pairs."""
    return any("pair" in asked.stamp for asked in answer.rows.values())


def plan(
    answers: list[Answer],
    by: str,
    reader: str = review_batch.CLAUDE,
    only: Set[int] | None = None,
) -> list[Plan]:
    """What these answers of the model ``by`` would do together. ``only``: the pairs that the
    preview carried out; nothing may be added to them, however long the yes took."""
    by = judge(by)
    asked = {item for a in answers for row in a.rows.values() for item in row.stamp["pair"]}
    notes = _notes(asked, reader)
    return _together([_sort_out(answer, by, notes) for answer in answers], only)


def _notes(ids: set[int], reader: str) -> dict[int, _Note]:
    """The notes of the pairs as they are now. Refuses if ``reader`` may no longer see one."""
    allowed, values = review_batch.visible(review_batch.may_see(reader))
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT i.id, {allowed}, i.status = 'active', COALESCE(s.trust, 'verified') = 'verified',
                   {sql_brought_back()}, COALESCE(s.kind = 'git', false),
                   COALESCE(i.supersede_reason LIKE 'review batch %%', false),
                   i.valid_from, i.project, i.title
            FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE i.id = ANY(%(ids)s)
            """,  # noqa: S608 — constant fragments; every value is bound
            {**values, "ids": list(ids)},
        ).fetchall()
    if not all(row[1] for row in rows):
        raise InvalidOperation("a pair has a note of a project that its reader may not see")
    return {row[0]: _Note(*row[2:]) for row in rows}


def _sort_out(answer: Answer, by: str, notes: dict[int, _Note]) -> Plan:
    """The verdicts of one answer by what they ask for."""
    rows = answer.rows.values()
    todo = Plan(
        code=answer.code,
        by=by,
        check=review_verdicts.check_word(answer, by),
        said={},
        go=[],
        both=[],
        left={},
        doubted=[],
        holds=set(),
        pairs={asked.qid: tuple(asked.stamp["pair"]) for asked in rows},
        shown={
            asked.qid: dict(zip(asked.stamp["pair"], asked.stamp["times"], strict=True))
            for asked in rows
        },
        notes=read_mask.hidden({item: (n.project, n.title) for item, n in notes.items()}),
    )
    for n, asked in sorted(answer.rows.items()):
        if asked.resolved and asked.closed_by.get("batch") == answer.code:
            continue  # by an earlier run of this answer, which was cut off later
        verdict, pair = answer.said.get(n), todo.pairs[asked.qid]
        if verdict:
            todo.said[asked.qid] = verdict
            # Also when the pair is settled already: the reader saw both notes and spoke for them.
            of = {"a": pair[:1], "b": pair[1:], "both": pair}.get(verdict.word, ())
            todo.holds.update(item for item in of if notes[item].active)
        gone = [notes[item] for item in pair if not notes[item].active]
        if gone and all(note.went_in_a_pair for note in gone):
            todo.left[asked.qid] = ELSEWHERE
        elif gone or asked.resolved:
            todo.left[asked.qid] = TOO_LATE
        elif verdict is None:
            todo.left[asked.qid] = answer.unusable.get(n, "no answer")
        elif verdict.word == "unsure":
            todo.left[asked.qid] = "the reader was not sure"
        elif verdict.word == "both":
            todo.both.append(asked.qid)
        else:
            going = Going(asked.qid, *(pair if verdict.word == "a" else pair[::-1]))
            if why := _why_it_stays(going, notes, asked.stamp.get("cut", [])):
                todo.left[asked.qid] = why
                todo.doubted.append((going, why))
            else:
                todo.go.append(going)
    return todo


def _why_it_stays(going: Going, notes: dict[int, _Note], cut: list[int]) -> str | None:
    old, new = notes[going.retire], notes[going.keep]
    if old.document:
        return DOCUMENT
    if old.confirmed or old.brought_back:
        return YOURS
    if going.retire in cut:
        return CUT
    return DATES if old.since and new.since and new.since < old.since else None


# --- beside each other ---------------------------------------------------------


def _together(plans: list[Plan], only: Set[int] | None) -> list[Plan]:
    """The plans as they are carried out beside each other."""
    verdicts = {(each.retire, each.keep) for todo in plans for each in _all_of(todo)}
    circles = {(old, new) for old, new in verdicts if _leads_to(new, old, verdicts)}
    heirs: dict[int, int] = {}
    for todo in plans:
        for each in todo.go:
            if (each.retire, each.keep) not in circles and (only is None or each.qid in only):
                heirs.setdefault(each.retire, each.keep)
    return [_beside_the_others(todo, heirs, circles, only) for todo in plans]


def _all_of(todo: Plan) -> list[Going]:
    return [*todo.go, *(going for going, _why in todo.doubted)]


def _leads_to(start: int, goal: int, verdicts: set[tuple[int, int]]) -> bool:
    """Whether the notes that hold, one against the other, lead from ``start`` to ``goal``."""
    after = defaultdict(set)
    for old, new in verdicts:
        after[old].add(new)
    met, waiting = set(), [start]
    while waiting:
        item = waiting.pop()
        if item == goal:
            return True
        if item not in met:
            met.add(item)
            waiting += after[item]
    return False


def end(item: int, heirs: dict[int, int]) -> int:
    """The note that is still there when ``item`` and all that take its place have gone."""
    while item in heirs:
        item = heirs[item]
    return item


def _beside_the_others(
    todo: Plan, heirs: dict[int, int], circles: set[tuple[int, int]], only: Set[int] | None
) -> Plan:
    left = dict(todo.left)
    for each in _all_of(todo):
        if (each.retire, each.keep) in circles:
            left[each.qid] = CIRCLE
    for qid in [*(each.qid for each in todo.go), *todo.both]:
        if only is not None and qid not in only:
            left.setdefault(qid, "the preview had left it alone")
    go = [e for e in todo.go if e.qid not in left and heirs[e.retire] == e.keep]
    goes_here = {each.qid for each in go}
    stays = {
        going.qid
        for going, why in todo.doubted
        if left[going.qid] == why and going.retire not in heirs
    }
    for qid in {*todo.said, *left} - goes_here - stays:
        # Whatever its reader said, a pair closes when one of its two notes goes.
        if heirs.keys() & set(todo.pairs[qid]) and left.get(qid) != TOO_LATE:
            left[qid] = ELSEWHERE
    doubted = [
        (going._replace(keep=end(going.keep, heirs)), why)
        for going, why in todo.doubted
        if going.qid in stays
    ]
    return todo._replace(
        go=go,
        both=[qid for qid in todo.both if qid not in left],
        left=left,
        doubted=doubted,
        holds=todo.holds - heirs.keys(),
    )


def in_order(plans: list[Plan]) -> list[tuple[Plan, Going]]:
    """Every note that goes, one after the other: the longer the way to the note that holds in
    the end, the sooner. So the note that takes the place of another is still there."""
    heirs = {each.retire: each.keep for todo in plans for each in todo.go}

    def steps(item: int) -> int:
        n = 0
        while item in heirs:
            item, n = heirs[item], n + 1
        return n

    found = [(todo, each) for todo in plans for each in todo.go]
    return sorted(found, key=lambda pair: -steps(pair[1].retire))
