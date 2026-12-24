"""kbworker.recall_after — what a session did after it was shown some notes.

For the count by hand (``kb eval help-draw``, PLAN.md §8). :class:`Session` reads the records of
one session in their order and keeps for each recall text (:mod:`kbworker.recall_join`):

* THE STEPS up to the next prompt: what the session said, what it called and what came back. The
  report of a job is no end, because the session goes on with the same work.
* SIGNALS up to the end of the session: a note that was opened, named by its number, replaced,
  linked or rejected.
* TAKEN WORDS among the steps: a path, a number or a name that stands in a note, was new to the
  session, and that the session used before anything else showed it.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from kbcore.read_mask import MARGIN
from kbcore.session_records import CLAUDE, PROGRAM, answered, record_text, speaker
from kbcore.typed_login import HIDDEN
from kbworker.recall_join import (
    PROVEN,
    REPORT,
    TYPED,
    Link,
    Log,
    Note,
    Prompt,
    Proof,
    blocks,
    link,
    notes_in,
    prompts_above,
    prove,
    recall_text_of,
    time_of,
    without_editor,
)

#: So much of a case is shown to a judge, in characters. What is kept is longer by MARGIN, so
#: that a credential which crosses the cut can still be found (kbcore.read_mask).
BEFORE_CHARS, PROMPT_CHARS, STEPS_CHARS, LAST_CHARS, NEXT_CHARS = 800, 1200, 2000, 500, 300
#: One step alone. The words of the session tell most, a result only how it went.
STEP_CHARS = {"says": 600, "does": 300, "gets": 200}
#: A word is new if it does not stand in so much of the session before the notes.
KNOWN_CHARS = 2_000_000

SIGNALS = ("opened", "named", "replaced", "linked", "rejected")
#: The calls that name a note, with the arguments that hold its number.
_CALLS = {
    "kb_get": ("opened", ("id",)),
    "kb_supersede": ("replaced", ("old_id",)),
    "kb_link": ("linked", ("src_item_id", "dst_item_id")),
}
_REVIEWS = ("kb_review_resolve", "kb_review_bulk")
_DIALOG = "AskUserQuestion"
_REJECTED = re.compile(r"\b(?:archived|rejected) item (\d{1,18})\b")
_NAMED = re.compile(r"(?:\bKB|\bid|\bitem|\bnote|#)[ :#]{0,3}(\d{1,18})\b", re.IGNORECASE)
_WORD = re.compile(r"[\w./-]+")
_MARKED = re.compile(r"[\d_/.-]")
_CLAUDE = frozenset({"assistant"})
_USER = frozenset({"user"})


@dataclass
class Shown:
    """One recall text, with the prompt that it answered and what came after it."""

    uuid: str
    session: str
    project: str
    at: datetime | None
    way: str  # over which parents the prompt was found
    notes: tuple[Note, ...]
    proof: Proof
    steps: list[tuple[str, str]] = field(default_factory=list)  # ("says", words), ...
    last: str = ""  # the session's last words before the next prompt
    next: str = ""  # that prompt
    signals: dict[str, set[int]] = field(default_factory=dict)
    taken: list[str] = field(default_factory=list)
    fresh: set[str] = field(default_factory=set, repr=False)  # only the notes hold them so far
    room: int = field(default=STEPS_CHARS, repr=False)


class Session:
    """Reads one session. ``log`` are the searches of the period."""

    def __init__(self, name: str, log: Log) -> None:
        self.shown: list[Shown] = []
        self.typed: list[Prompt] = []
        self._name, self._log = name, log
        self._chain: dict[str, Link] = {}
        self._open: list[Shown] = []  # the texts whose next prompt did not come yet
        self._of_note: dict[int, list[Shown]] = {}
        self._last = ""  # the session's last words so far
        self._known: deque[str] = deque()
        self._known_chars = 0
        self._reviews: set[str] = set()  # the calls that may reject a note
        self._dialogs: set[str] = set()  # and those that asked the person something

    def take(self, project: str, line: str, record: dict[str, Any]) -> None:
        """The next record. One that was sent twice counts once; bookkeeping has no uuid."""
        uuid = record.get("uuid")
        if not isinstance(uuid, str) or uuid in self._chain or record.get("isSidechain"):
            return
        here = self._chain[uuid] = link(record, self._last)
        if record.get("type") == "assistant":
            self._own(record)
        elif text := recall_text_of(record):
            self._recalled(project, uuid, record, notes_in(text))
        else:
            if here.prompt and here.prompt.kind not in (REPORT, PROGRAM):
                self._prompted(here.prompt)
            self._told(line, record)
        self._remember(line)

    def _prompted(self, prompt: Prompt) -> None:
        for shown in self._open:
            shown.next = without_editor(prompt.text)[: NEXT_CHARS + MARGIN]
        self._open = []
        if prompt.kind == TYPED:
            self.typed.append(prompt)

    def _recalled(
        self, project: str, uuid: str, record: dict[str, Any], notes: tuple[Note, ...]
    ) -> None:
        at = time_of(record)
        prompts, way = prompts_above(record.get("parentUuid"), self._chain)
        proof = prove(at, notes, prompts, self._log)
        shown = Shown(uuid, self._name, project, at, way, notes, proof)
        self.shown.append(shown)
        if proof.verdict != PROVEN:
            return
        known = "\n".join(self._known).lower()
        words = telling_words(" ".join(note.says for note in notes))
        shown.fresh = {word for word in words if word not in known}
        self._open.append(shown)
        for item in proof.ids:
            self._of_note.setdefault(item, []).append(shown)

    def _own(self, record: dict[str, Any]) -> None:
        """What the session itself said and called."""
        if speaker(record) != CLAUDE:  # an error of the API has the same type
            return
        if says := record_text(record, _CLAUDE):
            self._last = says[-(BEFORE_CHARS + MARGIN) :]
            for shown in self._open:
                shown.last = says[-(LAST_CHARS + MARGIN) :]
            self._step("says", says)
            self._use(says)
            for number in _NAMED.findall(says):
                self._signal("named", number)
        for call in blocks(record):
            if call.get("type") != "tool_use":
                continue
            does = call_text(call.get("name"), call.get("input"))
            self._step("does", does)
            self._use(does)
            self._call(str(call.get("name")).rsplit("__", 1)[-1], call)

    def _call(self, name: str, call: Mapping[str, Any]) -> None:
        signal, arguments = _CALLS.get(name, ("", ()))
        given = call.get("input")
        for argument in arguments if isinstance(given, dict) else ():
            self._signal(signal, given.get(argument))
        for some, calls in ((_REVIEWS, self._reviews), ((_DIALOG,), self._dialogs)):
            if name in some and isinstance(call.get("id"), str):
                calls.add(call["id"])

    def _told(self, line: str, record: dict[str, Any]) -> None:
        """What came to the session from outside: results, files, words of others. The result of a
        question dialog repeats the answers, also a login that :func:`answered` hides. Where that
        finds no answer (the dialog was refused with some words, or a client writes another
        format), what somebody typed is not shown at all."""
        dialog = "\n".join(a.text for a in answered(record.get("toolUseResult")))
        for result in blocks(record):
            if result.get("type") != "tool_result":
                continue
            call = result.get("tool_use_id")
            call = call if isinstance(call, str) else ""
            said = {"type": "user", "content": result.get("content")}
            words = HIDDEN if call in self._dialogs else record_text(said, _USER, notices=True)
            self._step("gets", text := dialog or words)
            if call in self._reviews:
                for number in _REJECTED.findall(text):
                    self._signal("rejected", number)
        if any(shown.fresh for shown in self._open):
            low = line.lower()
            for shown in self._open:
                shown.fresh = {word for word in shown.fresh if word not in low}

    def _step(self, kind: str, text: str) -> None:
        for shown in self._open:
            if text and shown.room > 0:
                shown.steps.append((kind, text[: STEP_CHARS[kind] + MARGIN]))
                shown.room -= min(len(text), STEP_CHARS[kind])

    def _use(self, text: str) -> None:
        low = text.lower() if self._open else ""
        for shown in self._open:
            used = {word for word in shown.fresh if word in low and _stands_in(word, low)}
            shown.fresh -= used
            shown.taken += sorted(used)

    def _signal(self, name: str, number: object) -> None:
        if not re.fullmatch(r"[0-9]{1,18}", digits := str(number)):
            return
        for shown in self._of_note.get(int(digits), ()):
            shown.signals.setdefault(name, set()).add(int(digits))

    def _remember(self, line: str) -> None:
        self._known.append(line[-KNOWN_CHARS:])
        self._known_chars += len(self._known[-1])
        while self._known_chars - len(self._known[0]) >= KNOWN_CHARS:
            self._known_chars -= len(self._known.popleft())


def call_text(name: object, given: object) -> str:
    """A tool call as words. The arguments are not written as JSON, because a judge copies the
    proof from here letter by letter."""
    parts = [
        f"{key}: {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}"
        for key, value in (given.items() if isinstance(given, dict) else ())
    ]
    return " ".join([str(name), *parts])


def telling_words(text: str) -> set[str]:
    """The words that a session would hardly find by itself, in small letters: of four or more
    characters, with a digit, one of ``_ / . -`` or a capital inside."""
    words = (word.strip("./-_") for word in _WORD.findall(text))
    return {
        word.lower()
        for word in words
        if len(word) >= 4 and (_MARKED.search(word) or any(c.isupper() for c in word[1:]))
    }


def _stands_in(word: str, text: str) -> bool:
    """As a word of its own, not as a part of a longer one."""
    return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text) is not None
