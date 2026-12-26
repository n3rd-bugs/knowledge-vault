"""kbcore.review_batch_report — what a review batch would do, did, and freed, in plain words.

The command line and the MCP tools print the same lines. What a batch did is read from its rows,
not from the run that carried it out: so the figures also hold after a cut, after an undo, and
weeks later.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any, NamedTuple

from kbcore import review_batch, scope
from kbcore.config import settings
from kbcore.db import connect
from kbcore.render import one_line
from kbcore.review_apply_rails import STAMP_KIND
from kbcore.review_verdicts import DOUBT_SHARE, GATE_MIN, Plan, agreement

#: Notes that the dry run names, the most shown first.
PREVIEW = 20
TITLE = 80

_WORDS = {"noise": "noise", "wrong": "wrong", "old": "old", "dup": "copies"}
_JUDGES = {
    review_batch.PERSON: "a person's",
    review_batch.BATCH: "from earlier batches",
    review_batch.MODEL: "the local model's",
}


class Done(NamedTuple):
    """A batch as it stands now. Its rows are those that asked something; the ones with a known
    answer are only in ``known``."""

    code: str
    at: str
    reader: str  # claude or codex
    by: str  # the model that judged; "" while there is no answer
    rows: int
    read: int  # rows with a verdict
    kept: int
    out: Counter[str]  # verdict -> notes that are out because of it
    confirm: int
    undone: int
    still_open: int
    freed: int  # the places of the notes that are out, in the 30 days before the batch
    places: int  # and those of all notes
    known: review_batch.Known

    @property
    def later(self) -> int:
        """Rows that were settled elsewhere: by the owner, by the night or in another batch."""
        done = self.kept + self.out.total() + self.confirm + self.undone + self.still_open
        return self.rows - done


def nothing(project: str | None, reader: str) -> str:
    """What stands in the place of a batch when no note waits. It names the projects that were
    asked for: a wrong name would look the same otherwise."""
    named = settings.review_codex_projects if reader == review_batch.CODEX else []
    if project:
        named = [project]
    where = f" in {', '.join(named)}" if named else ""
    return (
        f"nothing to judge{where}: no machine note waits, "
        "or each was in a batch of the last 24 hours"
    )


def preview(todo: Plan) -> str:
    """The dry run."""
    out = sorted(todo.go.retire, key=lambda r: -todo.shown[r.qid])
    kept = len(todo.keep) + len(todo.go.winners)
    read = len(out) + kept + len(todo.confirm)
    freed = sum(todo.shown[r.qid] for r in out)
    head = f"batch {todo.code}, judged by {todo.by}: {read} notes."
    lines = [f"{head} Dry run, nothing is changed."]
    words = Counter(todo.said[r.qid].word for r in out)
    lines.append(f"{len(out)} would go{_by_word(words)}. They {_took(freed, todo.places)}")
    for r in out[:PREVIEW]:
        project, title = todo.go.titles[r.qid]
        said = todo.said[r.qid]
        word = f"copy of item {r.dup_of}" if said.word == "dup" else said.word
        title = one_line(title)[:TITLE]
        lines.append(f'  {todo.shown[r.qid]}x {project} "{title}" {word}: {said.why}')
    if len(out) > PREVIEW:
        lines.append(f"  ... and {len(out) - PREVIEW} more, shown less often")
    lines.append(f"{kept} would be kept. Worth your yes: {len(todo.confirm)}.")
    lines += [f"{n} left as they are: {why}" for why, n in sorted(todo.untouched.items())]
    lines += _measured(todo.known)
    return "\n".join(lines)


def result(code: str, raced: int = 0) -> str:
    """What was done with a batch, what is left to judge, and how to take it back."""
    (done,) = _read(code)
    lines = [f"batch {code} is done: {done.by} read {done.read} notes."]
    lines.append(_what(done) + ".")
    if done.confirm:
        lines.append("Worth your yes: kb review list --show confirm")
    if raced:
        lines.append(f"{raced} were changed by somebody else at the same time and left alone.")
    lines.append(f"The notes turned down {_took(done.freed, done.places)}")
    lines += _measured(done.known)
    may_see = None if done.reader == review_batch.CLAUDE else settings.review_codex_projects
    lines.append(_waiting(may_see))
    lines.append(f"Take it back with: {undo(code)}")
    return "\n".join(lines)


def _waiting(projects: list[str] | None = None) -> str:
    until = datetime.now(UTC)
    rows = review_batch.waiting(projects, until=until)
    shown = {row.item_id: row.shown for row in rows if row.shown}
    took = _took(sum(shown.values()), review_batch.places(until))
    return f"Shown notes waiting: {len(shown)}. They {took}"


def undo(code: str) -> str:
    return f"kb review undo-auto --batch {code}"


def table() -> str:
    """Every batch, the oldest first, and what they did together."""
    scope.require_owner("a review batch")
    batches = _read()
    if not batches:
        return f"no batch yet\n{_waiting()}"
    lines = []
    for done in batches:
        head = f"{done.code}  {done.at[:10]}  "
        if not done.read:
            lines.append(f"{head}{done.rows} notes, no answer yet")
            continue
        back = "TAKEN BACK. " if done.undone else ""
        share = f"{done.freed / done.places:.1%} of the places freed; " if done.places else ""
        known = f"known answers: {_known(done.known)}"
        lines.append(f"{head}{back}{done.by} read {done.read}: {_what(done)}; {share}{known}")
    judged = [done for done in batches if done.read]
    share = sum(done.freed / done.places for done in judged if done.places)
    lines.append(
        f"together: {sum(d.read for d in judged)} notes read, "
        f"{sum(d.out.total() for d in judged)} turned down, {share:.1%} of the places freed"
    )
    return "\n".join([*lines, _waiting(), f"take one back with: {undo('CODE')}"])


def _read(code: str | None = None) -> list[Done]:
    """The batches from the stamps on their rows, the oldest first."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT b.key, b.value, rq.resolved, COALESCE(rq.detail->'auto_resolution', '{}'::jsonb),
                   rq.detail->'confirm'->>'batch'
            FROM review_queue rq, jsonb_each(rq.detail->'batches') b
            WHERE %(code)s::text IS NULL OR b.key = %(code)s
            """,
            {"code": code},
        ).fetchall()
    batches: dict[str, list[tuple[dict[str, Any], bool, dict[str, Any], str | None]]] = {}
    for key, *row in rows:
        batches.setdefault(key, []).append(tuple(row))
    return sorted((_sum_up(key, found) for key, found in batches.items()), key=lambda d: d.at)


def _sum_up(code: str, rows: list[tuple[dict[str, Any], bool, dict[str, Any], str | None]]) -> Done:
    asked = [row for row in rows if "expect" not in row[0]]
    known: dict[tuple[str, str], list[bool]] = {}
    for stamp, *_ in rows:
        if "expect" in stamp and "verdict" in stamp:
            gone, expect = stamp["verdict"] not in ("keep", "confirm"), stamp["expect"]
            known.setdefault((stamp["judge"], expect), []).append(gone == (expect == "gone"))
    out: Counter[str] = Counter()
    kept = undone = freed = confirm = still_open = 0
    for stamp, resolved, closed_by, yes in asked:
        ours = closed_by.get("batch") == code
        if ours and "undone_at" in closed_by:
            undone += 1
        elif ours and resolved and closed_by["kind"] == STAMP_KIND:
            out[stamp["verdict"]] += 1
            freed += stamp["shown"]
        elif ours and resolved:
            kept += 1
        elif not resolved:
            confirm += yes == code
            still_open += yes != code
    stamps = [row[0] for row in rows]
    return Done(
        code=code,
        at=max(s["at"] for s in stamps),
        reader=stamps[0]["reader"],
        by=next((s["by"] for s in stamps if "by" in s), ""),
        rows=len(asked),
        read=sum("verdict" in row[0] for row in asked),
        kept=kept,
        out=out,
        confirm=confirm,
        undone=undone,
        still_open=still_open,
        freed=freed,
        places=stamps[0]["places"],
        known={key: (sum(agree), len(agree)) for key, agree in known.items()},
    )


# --- the words -----------------------------------------------------------------


def _what(done: Done) -> str:
    parts = [f"kept {done.kept}", f"turned down {done.out.total()}{_by_word(done.out)}"]
    rest = {
        "worth your yes": done.confirm,
        "taken back": done.undone,
        "still open": done.still_open,
        "settled elsewhere": done.later,
    }
    return ", ".join([*parts, *(f"{name} {n}" for name, n in rest.items() if n)])


def _by_word(words: Counter[str]) -> str:
    parts = [f"{name} {words[word]}" for word, name in _WORDS.items() if words[word]]
    return f" ({', '.join(parts)})" if parts else ""


def _took(freed: int, places: int) -> str:
    share = f" ({freed / places:.1%})" if places else ""
    return f"took {freed} of the {places} places in the last 30 days{share}."


def _measured(known: review_batch.Known) -> list[str]:
    lines = [f"Known answers: {_known(known)}"]
    kept, of = agreement(known, "keep")
    if of < GATE_MIN:
        lines.append(
            "Too few notes that were kept before, so nothing refuses a bad reader here: "
            "look at some of these notes."
        )
    elif of - kept >= GATE_MIN and (of - kept) / of >= DOUBT_SHARE:
        lines.append(
            f"It threw out {of - kept} of {of} notes that were kept before, more than a good "
            "reader does: look at some of these notes."
        )
    gone, of = agreement(known, "gone")
    if of >= 6 and (of - gone) / of >= 0.8:
        lines.append(
            f"It kept {of - gone} of {of} notes that a person or an earlier batch turned down. "
            "It may have skipped some of the text. Look at a few examples."
        )
    return lines


def _known(known: review_batch.Known) -> str:
    """What was kept and what was turned down stand apart: added up, a reader that keeps
    everything would look like a good one."""
    parts = []
    for judge, whose in _JUDGES.items():
        words = [
            f"{agree} of {of} {word}"
            for expect, word in (("keep", "kept"), ("gone", "turned down"))
            for agree, of in [known.get((judge, expect), (0, 0))]
            if of
        ]
        parts += [f"{whose} {' and '.join(words)}"] if words else []
    return ", ".join(parts) or "none in this batch"
