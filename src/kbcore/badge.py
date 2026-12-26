"""kbcore.badge — what stands in front of a note in a search result, in a recalled line and in
``kb_get`` (PLAN.md §5.4).

`unverified · acme · 2026-12-22 · id 42`: how far it can be trusted, whose it is and how old. An
answer of the owner (:mod:`kbcore.answers`) is named as one, with the day on which it was given:

`unverified · answer of the owner, approves nothing new · acme · 2026-12-22 · id 42`

Many of these answers let a session do something once ("Push it"). A later session, also one of
another project, must not take that for a leave of its own, so the mark itself says so.

Only the mark in ``meta`` counts, which no client can write (what it proves:
:mod:`kbcore.answers`). What a text says about itself is never read.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kbcore.models import ItemDetail, SearchHit

OWNER = "owner"  # the value of meta.said_by
SAID_BY_OWNER = "answer of the owner, approves nothing new"


def said_by(meta: Any) -> str | None:
    """Whose own words the note with this ``meta`` holds; None for every other note.

    An answer always has its quote. The version before this one handed the mark on to a correction,
    without the quote (:mod:`kbcore.supersede`), and that holds the words of whoever corrected."""
    if not isinstance(meta, dict) or "quote" not in meta:
        return None
    return OWNER if meta.get("said_by") == OWNER else None


def said_at(meta: Any) -> datetime | None:
    """Older extractions have no record time."""
    if not isinstance(meta, dict) or not isinstance(stamp := meta.get("said_at"), str):
        return None
    try:
        at = datetime.fromisoformat(stamp)
        return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        return None


def facts(note: SearchHit | ItemDetail) -> str:
    """What a reader has to know before the text."""
    whose, day = [], note.said_at or note.created_at
    if note.said_by:
        whose, day = [SAID_BY_OWNER], note.valid_from or day
    known = [note.trust, *whose, note.project, day.date().isoformat(), f"id {note.item_id}"]
    return " · ".join(known)
