"""kbcore.guide_prompt — how a project's guide gets into a request to a model (PLAN.md §7.2).

At the end of the instructions, never into the transcript: a quote is looked for in the
transcript alone (:func:`kbworker.sessions.gate_quotes`), so a note that quotes the guide is
refused. A reader learns from it what the names mean and what is worth keeping. The judge learns
only the names; without them it might refuse a note for a word that the transcript does not
explain.

Without a guide nothing here adds a character or an argument, so every request and every call is
the one that it would be if there were no guides. Pure text: the guide itself comes from
:mod:`kbcore.project_guide`.
"""

from __future__ import annotations

import hashlib

_FOR_READER = (
    "\n\nBackground on this project, written by its owner. It is NOT part of the transcript: "
    "never quote it and never make an item from it. Use it to understand names and to decide "
    "what is worth keeping.\n"
)
_FOR_JUDGE = (
    "\n\nBackground on this project, written by its owner. It only explains names. The evidence "
    "for the item must stand in the transcript.\n"
)


def for_reader(system: str, guide: str) -> str:
    """The instructions ``system`` of a model that takes notes from a text, with the guide."""
    return f"{system}{_FOR_READER}{guide}" if guide else system


def for_judge(system: str, guide: str) -> str:
    """The instructions ``system`` of a model that judges a note by its text, with the guide."""
    return f"{system}{_FOR_JUDGE}{guide}" if guide else system


def argument(guide: str) -> dict[str, str]:
    """``guide=`` for a call on the way to a model; nothing without a guide."""
    return {"guide": guide} if guide else {}


def mark(guide: str) -> str:
    """Eight characters that tell one guide from another."""
    return hashlib.sha256(guide.encode("utf-8")).hexdigest()[:8]


def stamp(guide: str) -> dict[str, str]:
    """What a note keeps of the guide that its readers had (``meta.extraction_pipeline``)."""
    return {"guide": mark(guide)} if guide else {}
