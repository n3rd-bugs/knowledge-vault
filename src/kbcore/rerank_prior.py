"""kbcore.rerank_prior — what counts beside relevance in the final order (PLAN.md §5.4).

The reranker reads the question and the text of a note and nothing else. Everything that is
served lies inside the window it sorts anew, so the small advantage that the merge gives to a
confirmed note, and to a note of the caller's own project, was lost there. This module gives
it back where it belongs: between notes that answer the question about equally well.

The advantage is added to the log-odds of the relevance. The reranker is sure of itself (a
fitting note gets 0.999, another one 0.00003, twenty points apart), so an advantage of one
point changes the order among good answers and never lifts a note that does not fit.

What the owner answered in a dialog (:mod:`kbcore.answers`) counts like a confirmed note here,
although its trust is ``unverified``: a machine wrote it down, but the owner said it.
"""

from __future__ import annotations

import math

from kbcore.config import settings

#: Keeps the log-odds finite. Beyond it notes are equal here and the raw relevance decides.
_EDGE = 1e-6


def order(conn, ids: list[int], scores: list[float], boost_project: str | None) -> list[int]:
    """``ids`` as they shall be served, best first. Without an advantage: by relevance alone."""
    verified, own = settings.kb_rerank_prior_verified, settings.kb_rerank_prior_project
    if not boost_project:
        own = 0.0
    plus: dict[int, float] = {}
    if verified or own:
        rows = conn.execute(
            "SELECT i.id, s.trust = 'verified' OR i.meta->>'said_by' = 'owner', i.project = %s "
            "FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE i.id = ANY(%s)",
            (boost_project, ids),
        ).fetchall()
        plus = {i: verified * bool(trusted) + own * bool(home) for i, trusted, home in rows}

    def standing(pair: tuple[float, int]) -> tuple[float, float]:
        score, item_id = pair
        sure = min(max(score, _EDGE), 1 - _EDGE)
        return math.log(sure / (1 - sure)) + plus.get(item_id, 0.0), score

    ranked = sorted(zip(scores, ids, strict=True), key=standing, reverse=True)
    return [item_id for _score, item_id in ranked]
