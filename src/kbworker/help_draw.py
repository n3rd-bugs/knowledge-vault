"""kbworker.help_draw — real cases for the count "did the notes that the KB showed help?".

Behind ``kb eval help-draw`` (PLAN.md §8). It is run by hand, only reads the database and asks no
model. :func:`collect` reads every stored transcript of a period; :func:`refusal` says why
nothing may be drawn from it: if too few texts find their prompt, or the log contradicts too
many pairs, then the format of the transcripts has changed and every case would be in doubt.

:func:`draw` chooses 80 typed prompts and 20 others. The order is that of a hash, so the same
data gives the same cases, and nobody chose them. Each project gets its share of the typed
prompts, and one long session cannot fill the count. Never drawn is a case that holds a question
of the private search test: the judges' files and answers must not repeat one.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import Any

from kbcore import eval_harness, recall_log
from kbcore.errors import InvalidOperation
from kbcore.render import one_line
from kbworker.recall_after import SIGNALS, Session, Shown
from kbworker.recall_join import (
    NEAR,
    NO_PROMPT,
    NOT_LOGGED,
    PROVEN,
    REFUTED,
    TYPED,
    Log,
    letters,
    lines,
)

#: Shares of all recall texts of the period.
MIN_PROVEN = 0.90
MAX_REFUTED = 0.01

TYPED_CASES, OTHER_CASES, NOTES = 80, 20, 40
#: From one session, and of the other cases from one project.
MAX_TYPED_OF_SESSION, MAX_OTHER_OF_SESSION, MAX_OTHER_OF_PROJECT = 5, 3, 10
#: New notes are judged from the last days of the period only.
NOTES_FROM = timedelta(days=7)
#: A shorter question ("pump relay") stands in many texts that do not quote it.
MIN_QUESTION_CHARS = 12


@dataclass
class Found:
    """What the stored transcripts of a period hold. ``until`` is exclusive."""

    since: datetime
    until: datetime
    shown: list[Shown] = field(default_factory=list)
    typed_prompts: int = 0

    def count(self, verdict: str) -> int:
        return sum(shown.proof.verdict == verdict for shown in self.shown)

    @property
    def proven(self) -> list[Shown]:
        return [shown for shown in self.shown if shown.proof.verdict == PROVEN]

    @property
    def typed_with_notes(self) -> int:
        """Typed prompts under which notes were shown, whether the log still knows it or not. A
        text can also say that the search found nothing."""
        texts = (s for s in self.shown if s.notes and s.proof.verdict in (PROVEN, NOT_LOGGED))
        return len({s.proof.prompt.uuid for s in texts if _typed(s)})

    @property
    def days(self) -> tuple[str, str]:
        """The first and the last day of the period."""
        return f"{self.since:%Y-%m-%d}", f"{self.until - timedelta(days=1):%Y-%m-%d}"


def collect(since: datetime, until: datetime) -> Found:
    """Every recall text of the period with its prompt, what the log says about the pair, and
    what came after it. A record that stands in two sessions (one was continued as a copy)
    counts once."""
    found = Found(since, until)
    log = Log(recall_log.asked(since - NEAR, until + NEAR))
    counted: set[str] = set()

    def new(uuid: str, at: datetime | None) -> bool:
        first = uuid not in counted
        counted.add(uuid)
        return first and (at is None or since <= at < until)

    for uri, pieces in groupby(recall_log.pieces(since, until), key=lambda piece: piece.uri):
        session = Session(uri.removeprefix("session:"), log)
        with closing(recall_log.contents(pieces)) as contents:
            for project, line, record in lines(contents):
                session.take(project, line, record)
        found.shown += [shown for shown in session.shown if new(shown.uuid, shown.at)]
        found.typed_prompts += sum(new(prompt.uuid, prompt.at) for prompt in session.typed)
    return found


def refusal(found: Found) -> str:
    """Why nothing can be drawn; empty if it can."""
    texts = len(found.shown)
    if not texts:
        return "no stored transcript of this period holds a recall text"
    if found.count(PROVEN) < MIN_PROVEN * texts:
        share = _percent(found.count(PROVEN), texts)
        need = f"{100 * MIN_PROVEN:.0f} %"
        return f"only {share} of the recall texts are proven, {need} are needed"
    if found.count(REFUTED) > MAX_REFUTED * texts:
        share = _percent(found.count(REFUTED), texts)
        return f"the log refutes {share} of the pairs, more than {100 * MAX_REFUTED:.0f} %"
    return ""


def figures(found: Found) -> list[str]:
    """What was found, in numbers. No word of a prompt or a note and no name of a project."""
    texts = len(found.shown)
    first, last = found.days
    out = [f"{first} to {last}: {texts} recall texts"]
    for verdict in (PROVEN, REFUTED, NOT_LOGGED, NO_PROMPT):
        number = found.count(verdict)
        out.append(f"  {verdict}: {number} ({_percent(number, texts)})")
    proven = found.proven
    out.append(f"way to the prompt: {_tally(_label(shown.way) for shown in found.shown)}")
    out.append(f"proven texts by prompt: {_tally(s.proof.prompt.kind for s in proven)}")
    others = [s for s in found.shown if s.proof.verdict in (REFUTED, NOT_LOGGED)]
    out.append(
        f"refuted or not in the log by prompt: {_tally(s.proof.prompt.kind for s in others)};"
        f" {sum(not shown.notes for shown in others)} of them hold no note that can be read"
    )
    out.append(f"typed prompts: {found.typed_prompts}, with notes: {found.typed_with_notes}")
    signals = [f"{name} {sum(name in s.signals for s in proven)}" for name in SIGNALS]
    taken = sum(bool(shown.taken) for shown in proven)
    out.append(f"signals in the proven texts: taken words {taken}, {', '.join(signals)}")
    return out


@dataclass
class Drawn:
    """The cases and notes of one count, in the order of the judges' files."""

    cases: list[Shown]
    notes: list[dict[str, Any]]
    left_out: dict[str, int]  # why, and how many

    @property
    def typed(self) -> list[Shown]:
        return [shown for shown in self.cases if _typed(shown)]


def questions(golden: Path | None) -> list[str]:
    """The questions of the private search test, as :func:`draw` compares them."""
    try:
        cases = eval_harness.load_golden(golden)
    except ValueError as e:  # its text holds nothing of a question (kbcore.eval_golden)
        raise InvalidOperation(str(e)) from None
    if not cases:
        raise InvalidOperation("the search test is missing or empty: name its file with --golden")
    asked = (one_line(case["q"]) for case in cases)
    return [question for question in asked if len(question) >= MIN_QUESTION_CHARS]


def draw(found: Found, asked: list[str], own: str = "") -> Drawn:
    """The cases for the judges. ``asked`` are the questions that no case may hold. ``own`` is
    the project of the KB itself: it never gets more places than its share."""
    once: dict[str, Shown] = {}
    for shown in sorted(found.proven, key=lambda s: (s.at, s.uuid)):
        once.setdefault(shown.proof.prompt.uuid, shown)
    went_on = [shown for shown in once.values() if shown.steps]
    pool = [shown for shown in went_on if not holds_question(_words_of(shown), asked)]
    pool.sort(key=_hash)

    typed = [shown for shown in pool if _typed(shown)]
    cases = list(typed)
    if len(typed) > TYPED_CASES:
        shares = Counter(shown.project for shown in once.values() if _typed(shown))
        cases = _fill([], typed, TYPED_CASES, MAX_TYPED_OF_SESSION, _places(shares))
        # What a limit left open goes to the other projects.
        room = {project: TYPED_CASES for project in shares if project != own}
        cases = _fill(cases, typed, TYPED_CASES, MAX_TYPED_OF_SESSION, room)
    others = [shown for shown in pool if not _typed(shown)]
    room = {shown.project: MAX_OTHER_OF_PROJECT for shown in others}
    cases += _fill([], others, OTHER_CASES, MAX_OTHER_OF_SESSION, room)

    first = max(found.since, found.until - NOTES_FROM)
    new = recall_log.new_notes(first, found.until, 2 * NOTES)
    notes = [n for n in new if not holds_question(f"{n['title']}\n{n['body']}", asked)]
    left_out = {
        "a second text of the same prompt": len(found.proven) - len(once),
        "no step after the notes": len(once) - len(went_on),
        "a question of the search test": len(went_on) - len(pool) + len(new) - len(notes),
    }
    return Drawn(sorted(cases, key=_place), notes[:NOTES], left_out)


def drawn_figures(drawn: Drawn, own: str) -> list[str]:
    """What was drawn, in numbers. The only project that is named is ``own``."""
    typed = drawn.typed
    projects = len({shown.project for shown in typed})
    out = [
        f"drawn: {len(typed)} typed cases from {projects} projects,"
        f" {len(drawn.cases) - len(typed)} other cases, {len(drawn.notes)} notes"
    ]
    if own:
        out.append(f"typed cases of {own}: {sum(shown.project == own for shown in typed)}")
    out.append(f"left out: {', '.join(f'{why} {n}' for why, n in drawn.left_out.items())}")
    return out


def holds_question(text: str, asked: Iterable[str]) -> bool:
    """Only letters and digits are compared: in a tool call a quote has a backslash before it."""
    text = letters(text)
    return any(words in text for words in map(letters, asked) if words)


def _words_of(shown: Shown) -> str:
    prompt = shown.proof.prompt
    parts = [prompt.before, prompt.text, *(note.says for note in shown.notes)]
    return "\n".join([*parts, *(text for _, text in shown.steps), shown.last, shown.next])


def _typed(shown: Shown) -> bool:
    return shown.proof.prompt.kind == TYPED


def _hash(shown: Shown, salt: str = "") -> str:
    return hashlib.sha256((salt + shown.uuid).encode("utf-8", "replace")).hexdigest()


def _place(shown: Shown) -> str:
    """Where a case stands in the files. With the hash that chose it, a kind of which only a few
    were chosen would stand together in the first file."""
    return _hash(shown, "place ")


def _fill(
    cases: list[Shown],
    pool: Iterable[Shown],
    places: int,
    of_session: int,
    of_project: Mapping[str, int],
) -> list[Shown]:
    """``cases`` and more of ``pool``, in its order, until there are ``places`` of them."""
    cases = list(cases)
    taken = {shown.uuid for shown in cases}
    sessions = Counter(shown.session for shown in cases)
    projects = Counter(shown.project for shown in cases)
    for shown in pool:
        room = projects[shown.project] < of_project.get(shown.project, 0)
        room = room and sessions[shown.session] < of_session and len(cases) < places
        if room and shown.uuid not in taken:
            cases.append(shown)
            sessions[shown.session] += 1
            projects[shown.project] += 1
    return cases


def _places(shares: Mapping[str, int]) -> dict[str, int]:
    """The typed cases of each project: its share of all, the largest remainders rounded up."""
    whole = sum(shares.values())
    exact = {project: TYPED_CASES * n / whole for project, n in shares.items()}
    places = {project: int(share) for project, share in exact.items()}
    rest = sorted(exact, key=lambda project: (places[project] - exact[project], project))
    for project in rest[: TYPED_CASES - sum(places.values())]:
        places[project] += 1
    return places


def _tally(values: Iterable[str]) -> str:
    return ", ".join(f"{name} {n}" for name, n in Counter(values).most_common()) or "none"


def _label(way: str) -> str:
    """A way is made of the names of record types. An unknown one could hold anything."""
    return " < ".join(
        name if re.fullmatch(r"[a-z][a-z0-9 '_-]{1,40}", name) else "unknown"
        for name in way.split(" < ")
    )


def _percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f} %" if whole else "0 %"
