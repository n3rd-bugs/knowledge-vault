"""kbworker.help_draw — real cases for the count "did the notes that the KB showed help?".

Behind ``kb eval help-draw`` (PLAN.md §8). It is run by hand, only reads the database and asks no
model. :func:`collect` reads every stored transcript of a period; :func:`refusal` says why
nothing may be drawn from it: if too few texts find their prompt, or the log contradicts too
many pairs, then the format of the transcripts has changed and every case would be in doubt.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import groupby

from kbcore import recall_log
from kbworker.recall_after import SIGNALS, Session, Shown
from kbworker.recall_join import (
    NEAR,
    NO_PROMPT,
    NOT_LOGGED,
    PROVEN,
    REFUTED,
    TYPED,
    Log,
    lines,
)

#: Shares of all recall texts of the period.
MIN_PROVEN = 0.90
MAX_REFUTED = 0.01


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
        """Typed prompts under which notes were shown, whether the log still knows it or not."""
        prompts = (s.proof.prompt for s in self.shown if s.proof.verdict in (PROVEN, NOT_LOGGED))
        return len({p.uuid for p in prompts if p and p.kind == TYPED})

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
    out.append(f"typed prompts: {found.typed_prompts}, with notes: {found.typed_with_notes}")
    signals = [f"{name} {sum(name in s.signals for s in proven)}" for name in SIGNALS]
    taken = sum(bool(shown.taken) for shown in proven)
    out.append(f"signals in the proven texts: taken words {taken}, {', '.join(signals)}")
    return out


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
