"""kbcore.review_batch_all — the triage in one go (PLAN.md §7.4).

The owner, 27 December 2026: "all in one go with one question". So every note that a session was
shown in the last 30 days is handed out at once, in as many batches as it takes, and after them
the open pairs of notes that contradict each other (:mod:`kbcore.review_pairs`). What all the
answers would do is one preview with one check word. Each batch stays a batch of its own: it is
judged alone, refused alone, and taken back alone.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping, Set
from typing import NamedTuple

from kbcore import (
    review_answer,
    review_batch,
    review_expire,
    review_pairs_plan,
    review_verdicts,
)
from kbcore.errors import InvalidOperation
from kbcore.review_verdicts import Plan

#: So many batches to judge in one go. A month of work was 22 of them, and each costs a model
#: about 70,000 tokens. What is left waits for the next time.
MOST = 40


class Together(NamedTuple):
    """What several answers would do."""

    plans: list[Plan]
    pairs: list[review_pairs_plan.Plan]
    refused: dict[str, str]  # code -> why its answer is not worth carrying out
    check: str


def draw(reader: str, project: str | None = None, left: int = 0) -> Iterator[review_batch.Batch]:
    """New batches, until each note that was shown in the last 30 days is in one. ``left`` older
    ones still wait for their judge, and count."""
    # A note can leave the list by its age before the first session is shown it. The night opens
    # such rows again, so many at a time: on 27 December 2026 a thousand notes were missing here.
    review_expire.reopen_shown_rows(cap=0)
    for _ in range(MOST - left):
        batch = review_batch.open_batch(project=project, reader=reader, shown_only=True)
        if batch is None:
            return
        yield batch


def plan(
    answers: Mapping[str, str],
    by: str,
    reader: str = review_batch.CLAUDE,
    only: Set[int] | None = None,
) -> Together:
    """What these answers (code -> text) of the model ``by`` would do, read-only. One that is
    refused does not stop the others. ``only``: the pairs that the preview carried out."""
    good, about_pairs, refused = [], [], {}
    for code, text in answers.items():
        try:
            answer = review_answer.check(text, code, reader, pairs=True)
            if review_pairs_plan.is_one(answer):
                about_pairs.append(answer)
            else:
                good.append(review_verdicts.sort_out(answer, by))
        except InvalidOperation as e:
            refused[code] = str(e)
    pairs = review_pairs_plan.plan(about_pairs, by, reader, only)
    gone = {each.retire for todo in pairs for each in todo.go}
    plans = review_verdicts.plan_together(good, gone)
    checked = json.dumps([[todo.code, todo.check] for todo in [*plans, *pairs]])
    return Together(plans, pairs, refused, hashlib.sha256(checked.encode()).hexdigest()[:8])
