"""kbcore.review_answer — the text that a strong model hands in about a batch of notes (§7.4).

An answer is the text of a model that read stored data, so it can only choose among a few words:
:func:`check` reads its lines and refuses it when too many of them say nothing usable. What the
words do is :mod:`kbcore.review_verdicts`.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any, NamedTuple

from kbcore import review_batch
from kbcore.db import connect
from kbcore.errors import InvalidOperation
from kbcore.render import one_line
from kbcore.scrub import scrub

WHY_CHARS = 120
#: An answer is refused when more than one line in ten says nothing usable.
UNUSABLE_ONE_IN = 10

_FIRST = re.compile(r"batch:?\s+([0-9a-f]{6})[.:]?", re.IGNORECASE)
#: "12. keep" and "12 old - over" are read as well: a refused answer costs a whole batch of tokens.
_LINE = re.compile(
    r"[.:)]?\s+(keep|noise|wrong|old|confirm|dup [ab])(?:(?:\s*:|\s+[-\u2013\u2014])\s*(.*))?",
    re.IGNORECASE,
)
#: The words for two notes that contradict each other (kbcore.review_pairs).
_PAIR = re.compile(
    r"[.:)]?\s+(a|b|both|unsure)(?:(?:\s*:|\s+[-\u2013\u2014])\s*(.*))?", re.IGNORECASE
)
_JUDGE = re.compile(r"[a-z0-9._-]{1,40}")


class AboutPairs(InvalidOperation):
    """The answer is about pairs of conflicting notes. A note can stand in pairs of many batches,
    so none of these is settled alone (kbcore.review_pairs)."""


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
    word: str  # keep, noise, wrong, old, dup or confirm; of a pair a, b, both or unsure
    why: str = ""
    same_as: int | None = None  # the item behind the letter of a dup


class Answer(NamedTuple):
    code: str
    rows: dict[int, Asked]  # by their number in the text
    said: dict[int, Said]
    unusable: dict[int, str]  # number -> why its line cannot be used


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


def check(
    text: str, code: str | None = None, reader: str = review_batch.CLAUDE, *, pairs: bool = False
) -> Answer:
    """Read an answer, which must be for the batch ``code`` if one is given. A line that cannot
    be used leaves its row open. The whole answer is refused when a number is not in the batch,
    or when too many lines cannot be used: then the others are not worth much either.
    ``reader`` as in :func:`rows_of`. An answer about ``pairs`` is only for who can settle them."""
    names = code_of(text)
    if code and names != code:
        raise InvalidOperation(f"the answer is for batch {names}, not for {code}")
    code, rows = names, rows_of(names, reader)
    if not pairs and any("pair" in asked.stamp for asked in rows.values()):
        raise AboutPairs(f"batch {code} is about pairs of notes: kb review verdicts --all")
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
            "each needs its number once, one of the words, and a reason unless it changes nothing"
        )
    return Answer(code, rows, usable, unusable | twice)


def _read(line: str, asked: Asked) -> Said | str:
    """The verdict in a line, or why it has none."""
    match = (_PAIR if "pair" in asked.stamp else _LINE).fullmatch(line)
    if match is None:
        return "an unknown word"
    word = match.group(1).lower()
    why = scrub(one_line(match.group(2) or ""))[0][:WHY_CHARS]
    if word not in ("keep", "unsure") and not why:
        return "no reason given"
    if not word.startswith("dup"):
        return Said(word, why)
    other = asked.stamp["near"].get(word[-1])
    return Said("dup", why, other) if other else "a letter that its note does not have"
