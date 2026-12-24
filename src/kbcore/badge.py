"""kbcore.badge — what stands in front of a note wherever it is shown (PLAN.md §5.4).

`unverified · acme · 2026-12-22 · id 42`: how far it can be trusted, whose it is and how old. An
answer of the owner (:mod:`kbcore.answers`) is named as one, with the day on which he gave it:

`unverified · answer of the owner · acme · 2026-12-22 · id 42`

Only the mark in ``meta`` counts. No client can write it, and what a text says about itself is
never read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kbcore.models import ItemDetail, SearchHit

OWNER = "owner"  # the value of meta.said_by
SAID_BY_OWNER = "answer of the owner"


def said_by(meta: Any) -> str | None:
    """Whose own words the note with this ``meta`` holds; None for every other note."""
    return OWNER if isinstance(meta, dict) and meta.get("said_by") == OWNER else None


def facts(note: SearchHit | ItemDetail) -> str:
    """What a reader has to know before the text."""
    whose, day = [], note.created_at
    if note.said_by:
        whose, day = [SAID_BY_OWNER], note.valid_from or day
    known = [note.trust, *whose, note.project, day.date().isoformat(), f"id {note.item_id}"]
    return " · ".join(known)
