"""kbcore.review_pairs_report — what batches of conflicting notes would do and did, in plain words
(:mod:`kbcore.review_pairs`). As for notes, what was done is read from the rows."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Any

from kbcore import review_batch, review_pairs
from kbcore.config import settings
from kbcore.db import connect
from kbcore.render import one_line
from kbcore.review_pairs_plan import CUT, DATES, DOCUMENT, YOURS, Going, Plan

#: Pairs that the dry run names, the most shown first.
PREVIEW = 20
TITLE = 60

_WHY = {
    YOURS: "saved with your key, confirmed or brought back",
    DOCUMENT: "a document: correct the file",
    CUT: "longer than what its reader saw",
    DATES: "began later than the other",
}


def pairs(n: int) -> str:
    return f"{n:,} pair{'' if n == 1 else 's'}"


def preview(*plans: Plan) -> str:
    """The dry run of all answers about pairs together."""
    go = [(todo, each) for todo in plans for each in todo.go]
    go.sort(key=lambda found: -found[0].shown[found[1].qid][found[1].retire])
    both = sum(len(todo.both) for todo in plans)
    left = Counter(why for todo in plans for why in todo.left.values())
    head = f"Conflicting notes, judged by {plans[0].by}: {pairs(len(go) + both + left.total())}."
    lines = [
        f"{head} Dry run, nothing is changed.",
        f"{len(go)} would go, because the other note of the pair holds. "
        f"{pairs(both)} without a conflict: both notes stay.",
    ]
    for todo, each in go[:PREVIEW]:
        times = todo.shown[each.qid][each.retire]
        project, old, new = _names(todo, each)
        why = todo.said[each.qid].why
        lines.append(f"  {times}x {project} {old} goes, {new} holds: {why}")
    if len(go) > PREVIEW:
        lines.append(f"  ... and {len(go) - PREVIEW} more, shown less often")
    lines += [f"{pairs(n)} left alone: {why}" for why, n in sorted(left.items())]
    return "\n".join([*lines, *_doubted(plans)])


def _doubted(plans: Iterable[Plan]) -> list[str]:
    """The notes that stay although their reader doubts them. No command stands beside them: what
    becomes of such a note is a decision of its own."""
    lines = []
    named: set[int] = set()
    for todo in plans:
        for each, why in todo.doubted:
            if each.retire not in named:
                named.add(each.retire)
                project, old, new = _names(todo, each)
                lines.append(
                    f"  {project} item {each.retire} {old} ({_WHY[why]}): "
                    f"item {each.keep} {new} holds, {todo.said[each.qid].why}"
                )
    if not lines:
        return []
    return ["These stay, though the judge doubts them. Only you can decide about them:", *lines]


def _names(todo: Plan, each: Going) -> tuple[str, str, str]:
    """The project of a pair, the note that would go, and the one that holds."""
    old, new = (f'"{one_line(todo.notes[i][1])[:TITLE]}"' for i in (each.retire, each.keep))
    return one_line(todo.notes[each.keep][0]), old, new


def result(codes: Iterable[str], raced: int = 0, reader: str = review_batch.CLAUDE) -> str:
    """What those of these batches did that were about pairs. Empty: none was."""
    done = [row for row in _read() if row["code"] in set(codes)]
    if not done:
        return ""
    may_see = None if reader == review_batch.CLAUDE else settings.review_codex_projects
    lines = [
        f"Conflicting notes: {pairs(sum(row['read'] for row in done))} judged, "
        f"{_what(done)}. Waiting: {pairs(len(review_pairs.ready(may_see)))}."
    ]
    if raced:
        lines.append(f"{pairs(raced)} changed by somebody else at the same time and left alone.")
    return "\n".join(lines)


def table() -> list[str]:
    """A line for each batch of pairs, the oldest first."""
    lines = []
    for row in _read():
        said = f"{pairs(row['pairs'])} of conflicting notes, no answer yet"
        if row["read"]:
            said = f"{row['by']} judged {pairs(row['read'])}: {_what([row])}"
        lines.append(f"{row['code']}  {row['at'][:10]}  {said}")
    return lines


def _what(done: list[dict[str, Any]]) -> str:
    n = {name: sum(row[name] for row in done) for name in ("out", "both", "back", "other", "open")}
    parts = [f"{n['out']} turned down", f"{pairs(n['both'])} without a conflict"]
    if n["other"]:
        parts.append(f"{pairs(n['other'])} closed because one of the two went elsewhere")
    if n["back"]:
        parts.append(f"{pairs(n['back'])} taken back")
    return ", ".join([*parts, f"{pairs(n['open'])} still open"])


def _read() -> list[dict[str, Any]]:
    """The batches of pairs from the stamps on their rows, the oldest first."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT code, max(at), max(by), count(*), count(verdict),
                   count(*) FILTER (WHERE ours AND resolved AND did ? 'retire'),
                   count(*) FILTER (WHERE ours AND resolved AND NOT did ? 'retire'),
                   count(*) FILTER (WHERE ours AND NOT resolved),
                   count(*) FILTER (WHERE NOT ours AND resolved),
                   count(*) FILTER (WHERE NOT ours AND NOT resolved)
            FROM (SELECT b.key AS code, b.value->>'at' AS at, b.value->>'by' AS by, rq.resolved,
                         b.value->>'verdict' AS verdict, rq.detail->'auto_resolution' AS did,
                         COALESCE(rq.detail->'auto_resolution'->>'batch' = b.key, false) AS ours
                  FROM review_queue rq, jsonb_each(rq.detail->'batches') b
                  WHERE b.value ? 'pair') found
            GROUP BY code ORDER BY 2
            """
        ).fetchall()
    names = ("code", "at", "by", "pairs", "read", "out", "both", "back", "other", "open")
    return [dict(zip(names, row, strict=True)) for row in rows]
