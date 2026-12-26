"""kbcore.review_verdicts — what a strong model said about a batch of notes (§7.4).

:mod:`kbcore.review_batch` wrote the text, the owner let Claude Code or Codex read it, and the
answer comes back here: :func:`check` reads its lines, :func:`plan` says what they would do, and
:func:`apply` does it with the parts of the owner's bulk run, each change stamped with the code
of the batch. ``kb review undo-auto --batch CODE`` takes all of it back.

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
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any, NamedTuple

from psycopg.types.json import Jsonb

from kbcore import read_mask, review, review_batch, review_rejects, review_triage, scope
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation
from kbcore.render import one_line
from kbcore.review_apply_rails import APPLIED_STATUS, Row, contested_items
from kbcore.review_apply_rows import close_kept
from kbcore.review_bulk_rejects import BulkPlan, split
from kbcore.review_bulk_rejects import apply as carry_out
from kbcore.scrub import scrub

OUT = ("noise", "wrong", "old")
CONFIRM_MAX = 5
WHY_CHARS = 120
#: An answer is refused when it throws out this share of what a person or an earlier batch had
#: kept, and at least so many of those notes. What one strong model keeps, another throws out in
#: 7 to 30 of 100 cases; one that reads nothing does so in 75.
GATE_SHARE, GATE_MIN = 0.70, 3
#: Of 14 such notes a reader that reads nothing throws out nine or fewer in one of four batches, so
#: it is not refused there. From this share on the report asks the owner to look.
DOUBT_SHARE = 0.50
#: ... or when more than one line in ten says nothing usable.
UNUSABLE_ONE_IN = 10
CHECK_FIRST = "Look at the preview first."

_FIRST = re.compile(r"batch:?\s+([0-9a-f]{6})[.:]?", re.IGNORECASE)
#: "12. keep" and "12 old - over" are read as well: a refused answer costs a whole batch of tokens.
_LINE = re.compile(
    r"[.:)]?\s+(keep|noise|wrong|old|confirm|dup [ab])(?:(?:\s*:|\s+[-\u2013\u2014])\s*(.*))?",
    re.IGNORECASE,
)
_JUDGE = re.compile(r"[a-z0-9._-]{1,40}")


class Asked(NamedTuple):
    """One row of a batch as it is now."""

    qid: int
    item_id: int
    stamp: dict[str, Any]  # detail.batches.<code>
    resolved: bool
    closed_by: dict[str, Any]  # detail.auto_resolution
    status: str
    trust: str
    project: str
    title: str


class Said(NamedTuple):
    word: str  # keep, noise, wrong, old, dup or confirm
    why: str = ""
    same_as: int | None = None  # the item behind the letter of a dup


class Answer(NamedTuple):
    code: str
    rows: dict[int, Asked]  # by their number in the text
    said: dict[int, Said]
    unusable: dict[int, str]  # number -> why its line cannot be used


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
    places: int
    known: review_batch.Known


# --- reading an answer ---------------------------------------------------------


def judge(name: str) -> str:
    """The name of the model that judged, as the stamps carry it."""
    if not _JUDGE.fullmatch(name.strip().lower()):
        raise InvalidOperation("the judge's name has at most 40 characters: a-z 0-9 . _ -")
    return name.strip().lower()


def code_of(text: str) -> str:
    """The batch that an answer belongs to. What stands before that line is no part of it."""
    for line in text.splitlines():
        if first := _FIRST.fullmatch(line.strip()):
            return first.group(1).lower()
    raise InvalidOperation('the answer has no line "batch CODE" in front of its verdicts')


def rows_of(code: str, reader: str = review_batch.CLAUDE) -> dict[int, Asked]:
    """The rows of a batch that still takes an answer, by their number in the text. ``reader`` is
    who will see what the answer does. That names notes, so it must be allowed to see them all."""
    projects = review_batch.may_see(reader)
    allowed, values = review_batch.visible(projects)
    with connect() as conn:
        found = conn.execute(
            f"""
            SELECT {allowed}, rq.id, i.id, rq.detail->'batches'->%(code)s::text, rq.resolved,
                   COALESCE(rq.detail->'auto_resolution', '{{}}'::jsonb), i.status,
                   COALESCE(s.trust, 'verified'), i.project, i.title
            FROM review_queue rq
            JOIN items i ON i.id = rq.item_id
            LEFT JOIN sources s ON s.id = i.source_id
            WHERE rq.detail->'batches' ? %(code)s
            """,  # noqa: S608 — a constant fragment; every value is bound
            {**values, "code": code},
        ).fetchall()
    if not found:
        raise InvalidOperation(f"there is no batch {code}")
    if not all(row[0] for row in found):
        whom = "this server does not show" if projects is None else "Codex may not see"
        raise InvalidOperation(f"batch {code} has notes of projects that {whom}")
    rows = {asked.stamp["n"]: asked for asked in (Asked(*row[1:]) for row in found)}
    if len(rows) != len(found):
        raise InvalidOperation(f"two rows of batch {code} have the same number")
    if any("done" in asked.stamp for asked in rows.values()):
        raise InvalidOperation(f"batch {code} is finished already")
    if any(a.closed_by.get("batch") == code and "undone_at" in a.closed_by for a in rows.values()):
        raise InvalidOperation(f"batch {code} was taken back")
    handed_out = max(datetime.fromisoformat(asked.stamp["at"]) for asked in rows.values())
    if datetime.now(UTC) - handed_out > review_batch.LIFETIME:
        raise InvalidOperation(f"batch {code} is of {handed_out:%Y-%m-%d}, more than a week old")
    return rows


def check(text: str, code: str | None = None, reader: str = review_batch.CLAUDE) -> Answer:
    """Read an answer, which must be for the batch ``code`` if one is given. A line that cannot
    be used leaves its row open. The whole answer is refused when a number is not in the batch,
    or when too many lines cannot be used: then the others are not worth much either.
    ``reader`` as in :func:`rows_of`."""
    names = code_of(text)
    if code and names != code:
        raise InvalidOperation(f"the answer is for batch {names}, not for {code}")
    code, rows = names, rows_of(names, reader)
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line and not line.startswith("```")]
    start = next(n for n, line in enumerate(lines) if _FIRST.fullmatch(line))
    said: dict[int, list[Said | str]] = defaultdict(list)
    bad = []
    for line in lines[start + 1 :]:
        number = re.match(r"\d+", line)
        if not number:
            bad.append(line)
            continue
        if len(number.group()) > 9:
            raise InvalidOperation("a row number has more than nine digits")
        n = int(number.group())
        if n not in rows:
            raise InvalidOperation(
                f"the answer names the number {number.group()}, "
                f"but batch {code} has the numbers 1 to {len(rows)}"
            )
        verdict = _read(line[number.end() :], rows[n])
        if isinstance(verdict, str):
            bad.append(line)
        said[n].append(verdict)
    total = len(lines) - start - 1
    if not total:
        raise InvalidOperation("the answer has no verdicts")
    unusable = {n: v[0] for n, v in said.items() if len(v) == 1 and isinstance(v[0], str)}
    twice = {n: "answered twice" for n, v in said.items() if len(v) > 1}
    usable = {n: v[0] for n, v in said.items() if len(v) == 1 and isinstance(v[0], Said)}
    lost = total - len(usable)
    if lost * UNUSABLE_ONE_IN > total:
        example = f", for example {scrub(bad[0])[0][:60]!r}" if bad else ""
        raise InvalidOperation(
            f"{lost} of the {total} lines cannot be used{example}: "
            "each needs its number once, one of the words, and a reason unless it is keep"
        )
    return Answer(code, rows, usable, unusable | twice)


def _read(line: str, asked: Asked) -> Said | str:
    """The verdict in a line, or why it has none."""
    match = _LINE.fullmatch(line)
    if match is None:
        return "an unknown word"
    word = match.group(1).lower()
    why = scrub(one_line(match.group(2) or ""))[0][:WHY_CHARS]
    if word != "keep" and not why:
        return "no reason given"
    if not word.startswith("dup"):
        return Said(word, why)
    other = asked.stamp["near"].get(word[-1])
    return Said("dup", why, other) if other else "a letter that its note does not have"


# --- what it would do ----------------------------------------------------------


def plan(answer: Answer, by: str) -> Plan:
    """What the answer of the model ``by`` would do, read-only. Refuses it when the reader threw
    out too much of what was kept before: then the rest is not worth more."""
    by, known = judge(by), _known(answer)
    # A retry after a cut has fewer rows to change but the same checked answer.
    checked = json.dumps([answer.code, by, sorted(answer.said.items())])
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
    rows = {asked.qid: asked for asked in answer.rows.values()}
    titles = {row.qid: (rows[row.qid].project, rows[row.qid].title) for row in go}
    todo = split(go, _on_their_way_out(go, {rows[q].item_id for q in keep + confirm}), titles)
    return Plan(
        code=answer.code,
        by=by,
        check=hashlib.sha256(checked.encode()).hexdigest()[:8],
        said=said,
        go=todo._replace(titles=read_mask.hidden(titles)),
        keep=keep,
        confirm=confirm,
        cut_off=cut_off,
        untouched=dict(untouched + Counter(todo.left_open)),
        shown={qid: asked.stamp.get("shown", 0) for qid, asked in rows.items()},
        places=max(asked.stamp["places"] for asked in rows.values()),
        known=known,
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
