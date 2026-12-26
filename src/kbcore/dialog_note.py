"""kbcore.dialog_note — a dialog that waits for the owner, in a line or two for their phone.

A session stands still while a dialog is open: a question with choices (``AskUserQuestion``) or a
plan to approve (``ExitPlanMode``). When nobody has answered for some minutes, the hook of that
machine sends a push and asks here for its text (:mod:`kbrest.turn_note`). No model is needed: the
question stands in the dialog. The rest is as in :mod:`kbcore.turn_note`: the same switch, plain
ASCII, no secret and no login on a locked phone, and nothing of it is kept.
"""

from __future__ import annotations

from typing import Any

from kbcore import tool_calls, turn_note, unicode_safe
from kbcore.config import settings
from kbcore.scrub import scrub

#: Stands in the numbers of ``kb tools``: how many dialogs stayed open that long.
COUNTED = "dialog_note"
QUESTION, PLAN = "AskUserQuestion", "ExitPlanMode"
TO_APPROVE = "Plan to approve: "
#: So much of a line stays free for the name of the question's tab. Claude Code asks for 12 letters.
NAME_MAX = 20


def lines(tool: str, given: Any) -> list[str]:
    """What the dialog of ``tool`` asks. Empty while the feature is off, for another tool, and for
    a dialog without words."""
    if not settings.turn_note_models or tool not in (QUESTION, PLAN) or not isinstance(given, dict):
        return []
    said = _plan(given.get("plan")) if tool == PLAN else _questions(given.get("questions"))
    if said:
        tool_calls.note(COUNTED, failed=False)
    return said


def _questions(asked: Any) -> list[str]:
    """The first question, with the name of its tab in front, and how many more there are."""
    asked = [q for q in asked if isinstance(q, dict)] if isinstance(asked, list) else []
    said = _sentences(asked[0].get("question")) if asked else []
    if not said:
        return []
    line = _question(said)
    name = " ".join(_sentences(asked[0].get("header")))
    if name and name.lower() not in line.lower():
        line = f"{name}: {line}"
    more = len(asked) - 1
    return [turn_note.shown(line) or turn_note.LOOK] + (
        [f"and {more} more question{'s' * (more > 1)}"] if more else []
    )


def _question(said: list[str]) -> str:
    """The sentence that asks, which mostly stands behind an explanation, or else the first one.
    "Which one?" says little without the sentence before it, so that comes along if it fits."""
    at = max((n for n, sentence in enumerate(said) if sentence.endswith("?")), default=0)
    both = f"{said[at - 1]} {said[at]}" if at else ""
    fits = len(said[at]) < turn_note.SHORT and len(both) <= turn_note.LINE_MAX - NAME_MAX
    return both if both and fits else said[at]


def _plan(plan: Any) -> list[str]:
    said = _sentences(plan)
    return [turn_note.shown(said[0], TO_APPROVE) or TO_APPROVE + turn_note.LOOK] if said else []


def _sentences(text: Any) -> list[str]:
    text = text[: turn_note.MESSAGE_MAX] if isinstance(text, str) else ""
    return turn_note.sentences(scrub(unicode_safe.clean(text))[0])
