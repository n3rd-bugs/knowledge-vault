"""kbcore.search_text_only — a search that still answers when nothing can embed it (PLAN.md §5.4).

The keyword and the identifier leg need no model, so an embedder that is away must not
end a search. It must not pass for a normal one either: the result carries :data:`NOTE`,
once on the list (an empty one has no hit to carry it; REST puts it in a header) and once
on every hit (the JSON answer of REST is a bare array of hits).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from kbcore.errors import EmbedderUnavailable
from kbcore.models import SearchHit

logger = logging.getLogger("kbcore.search")

NOTE = "meaning search is down, text matches only"
#: Callers that nobody waits for, so they may wait longer for a vector: the search test, and
#: a deep search, whose planning has just taken the one local model slot.
PATIENT = (None, "deepsearch")

Rows = list[tuple[int, str]]


class TextOnlyHits(list[SearchHit]):
    """The hits of a search that ran without its vector leg; otherwise a plain list."""


def vector_rows(leg: Callable[[bool], Rows], tool: str | None) -> tuple[Rows, bool]:
    """``(rows, text_only)`` of the vector leg; no rows when no host could embed the query.
    ``leg`` is told whether it may be patient (:data:`PATIENT`).

    With ``tool=None`` (the search test) the error goes through: a night without the
    embedder must fail loudly, never be measured as a normal one.
    """
    try:
        return leg(tool in PATIENT), False
    except EmbedderUnavailable as e:
        if tool is None:
            raise
        logger.warning("%s (%s): %s", NOTE, tool, e)
        return [], True


def mark(hits: list[SearchHit]) -> TextOnlyHits:
    """``hits`` as the result of a text-only search."""
    for h in hits:
        h.search_note = NOTE
    return TextOnlyHits(hits)


def note(hits: list[SearchHit]) -> str | None:
    """What a surface must say above ``hits``, or None after a normal search."""
    return NOTE if isinstance(hits, TextOnlyHits) else None
