"""kbcore.review_batch_all — the triage in one go (PLAN.md §7.4).

The owner, 27 December 2026: "all in one go with one question". So every note that a session was
shown in the last 30 days is handed out at once, in as many batches as it takes, and what all the
answers would do is one preview with one check word. Each batch stays a batch of its own: it is
judged alone, refused alone, and taken back alone.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from typing import NamedTuple

from kbcore import review_answer, review_batch, review_verdicts
from kbcore.errors import InvalidOperation
from kbcore.review_verdicts import Plan

#: So many batches to judge in one go. A month of work was 22 of them, and each costs a model
#: about 70,000 tokens. What is left waits for the next time.
MOST = 40


class Together(NamedTuple):
    """What several answers would do."""

    plans: list[Plan]
    refused: dict[str, str]  # code -> why its answer is not worth carrying out
    check: str


def draw(reader: str, project: str | None = None, left: int = 0) -> Iterator[review_batch.Batch]:
    """New batches, until each note that was shown in the last 30 days is in one. ``left`` older
    ones still wait for their judge, and count."""
    for _ in range(MOST - left):
        batch = review_batch.open_batch(project=project, reader=reader, shown_only=True)
        if batch is None:
            return
        yield batch


def plan(answers: Mapping[str, str], by: str, reader: str = review_batch.CLAUDE) -> Together:
    """What these answers (code -> text) of the model ``by`` would do, read-only. One that is
    refused does not stop the others."""
    good, refused = [], {}
    for code, text in answers.items():
        try:
            good.append(review_verdicts.sort_out(review_answer.check(text, code, reader), by))
        except InvalidOperation as e:
            refused[code] = str(e)
    plans = review_verdicts.plan_together(good)
    checked = json.dumps([[todo.code, todo.check] for todo in plans])
    return Together(plans, refused, hashlib.sha256(checked.encode()).hexdigest()[:8])
