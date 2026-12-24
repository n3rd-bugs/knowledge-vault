"""kbcore.session_records — what ONE record of a Claude Code transcript says, and who says it.

The format is Claude Code's own and is not documented; the shapes below were read from real
transcripts (2026-12-23). Three kinds of record hold words that a person or an agent wrote:

- ``user`` and ``assistant``: the text blocks of the message.
- ``user`` with ``toolUseResult.answers``: a question dialog. The answers come back as the
  result of a tool, so the text blocks do not hold them, and nobody else wrote them down.
- ``attachment`` of type ``queued_command``: what arrived WHILE the session was working: a
  message the person typed, the report of an agent, a message from another session. The same
  text between two turns is an ordinary ``user`` record.

Everything else is machinery: tool calls and their results, file snapshots, settings. So are
the notices about background commands: only the report of an agent is read
(:func:`kbcore.program_text.report`). With ``KB_PROGRAM_TEXT`` so are the sentences that the
program puts around what others wrote.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any, NamedTuple

from kbcore import program_text
from kbcore.config import settings

#: A piece of a transcript in which nobody said anything is a few KB of bookkeeping (19 in three
#: weeks, the largest 6 KB). In a larger one the words are there and this module missed them.
SILENT_MAX_CHARS = 100_000
#: Of every real piece over 1 MB at least 0.3 percent was words. Under this it counts as silent.
FEW_WORDS = 0.001

#: What arrives while a session works: a message (typed, or from another session) or the report
#: of a background task. Other modes are commands for the program itself.
_SPOKEN_MODES = ("prompt", "task-notification")
_NOTICE = program_text.NOTICE
_ANSWER = "Answer: "
#: A question that asks for a credential. The scrubber knows one by its form or by the word
#: before it, and here that word stands in another line.
_ASKS_SECRET = re.compile(r"pass(?:word|phrase|code)|secret|api.?key|access.?token", re.IGNORECASE)
_WORDS = (
    r"(?:pass)?keys?|cred(?:ential)?s?|(?:log|sign)[ -]?(?:ins?|into)|log[ -]?on"
    r"|puk|pwd?|passwd|passwort|kennwort|zugangsdaten|psk|otp|2fa"
    r"|(?:one-?time|verification|security|access|recovery|backup|pairing|unlock|sms|app"
    r"|\d[ -]?digit)[ -]?codes?"
)
#: Words for a login or a PIN. Each has a second meaning: "the primary key", "pin 12".
_LOGIN = re.compile(rf"\b(?:{_WORDS}|tokens?|pins?)\b", re.IGNORECASE)
#: Words beside which a password stands now and then: "Which user shall I test with?"
_BESIDE = re.compile(
    rf"\b(?:{_WORDS}|token|users?|usernames?|accounts?|auth(?:enticat\w+)?|unlock|access"
    r"|bearer|pass(?=:? (?:is )?\S*\d))\b",
    re.IGNORECASE,
)
#: What a program returns is no PIN: "Which error code?" / "4001 for a missing field".
_PIN = re.compile(
    r"\b(?:pins?|puk|otp|2fa|unlock|(?<!error )(?<!exit )(?<!status )(?<!return )(?:pin)?codes?)\b",
    re.IGNORECASE,
)
#: What a password looks like and a word does not: six signs with a letter and a digit among them,
#: but not sha256 or OAuth2. And a PIN: a number of its own with four digits or more. Every part
#: has an end, because somebody may paste a whole log.
_LIKE_A_PASSWORD = re.compile(
    r"(?<!\w)(?!(?:sha|aes|rsa|ed|base|hmac|oauth|uuid|utf)-?\d{1,5}\b)"
    r"(?=[^\s=]{0,40}?\d)(?=[^\s=]{0,40}?[^\W\d_])\S{6}",
    re.IGNORECASE,
)
_LIKE_A_PIN = re.compile(r"(?<![\w.-])(?<!\d[:/])(?:\d{4,}|\d{3} \d{3})(?![\w-]|[.:/]\d)")
_HIDDEN = "[REDACTED:answer]"

#: Whose words a record holds (:func:`speaker`).
PERSON, CLAUDE, AGENT, SESSION, SUMMARY, PROGRAM = (
    "person",
    "claude",
    "agent",
    "session",
    "summary",
    "program",
)
#: How a text of the program itself begins, where no mark of the record says so. What the editor
#: puts in front of a typed message (``<ide_opened_file>``, ``<ide_selection>``) is not here.
_OF_THE_PROGRAM = re.compile(
    r"\s*(?:<(?:command-(?:name|message|args)|local-command-(?:stdout|stderr|caveat)"
    r"|bash-(?:input|stdout|stderr)|system-reminder|user-prompt-submit-hook)>"
    r"|\[Request interrupted)"
)


def records(data: bytes) -> Iterator[dict[str, Any]]:
    """The records of a piece of a transcript, in their order. A line that does not parse costs
    only itself: one that was cut at the end of the piece or is only half written, one with a
    number of 5,000 digits (ValueError), one that is nested 50,000 deep (RecursionError)."""
    for line in data.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            # Decoded before json.loads: from bytes it guesses the encoding by the first four,
            # takes a line with leading NULs for UTF-16 or 32, and raises a UnicodeDecodeError.
            obj = json.loads(line.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            yield obj


def speaker(obj: dict[str, Any]) -> str:
    """Who said the words that :func:`record_text` gives for this record.

    - ``person``: typed at the machine, also while the session worked; the answers in a dialog.
    - ``claude``: the session's own answer.
    - ``agent``: the report of an agent, and all that one of its records holds.
    - ``session``: a message from another session.
    - ``summary``: written at a compaction; it repeats older words under a new date.
    - ``program``: Claude Code itself: a command, its output, an error, the text of a skill.

    Not every record names its sender (``origin``); which ones do depends on the version of
    the client. Without it only the beginning of a text tells the program's own from a
    person's, and what carries no mark at all counts as a person's."""
    kind = obj.get("type") or obj.get("role")
    if obj.get("isCompactSummary"):
        return SUMMARY
    message = obj.get("message")
    message = message if isinstance(message, dict) else obj
    if kind == "assistant":
        if obj.get("isApiErrorMessage") or message.get("model") == "<synthetic>":
            return PROGRAM
        return AGENT if obj.get("isSidechain") else CLAUDE
    sent, content = obj, message.get("content")
    if kind == "attachment" and isinstance(note := obj.get("attachment"), dict):
        sent, content = note, note.get("prompt")
        if note.get("commandMode") == "task-notification":
            return AGENT
    origin = sent.get("origin")
    origin = origin.get("kind") if isinstance(origin, dict) else None
    if origin == "peer":
        return SESSION
    text = _blocks(content, True)
    if origin == "task-notification" or text.startswith(_NOTICE) or obj.get("isSidechain"):
        return AGENT
    if _OF_THE_PROGRAM.match(text):
        return PROGRAM
    if origin == "human":
        return PERSON
    return PROGRAM if origin or obj.get("isMeta") else PERSON


def record_text(
    obj: dict[str, Any], roles: frozenset[str], *, notices: bool = False, cut: bool | None = None
) -> str:
    """The words in one transcript record; empty for machinery. ``roles`` are the record
    types that count as conversation. ``notices`` keeps the program's notices whole, as they
    were read until 2026-12-24: a repair that looks up an old quote needs that text.

    ``cut`` leaves out the program's own sentences (:func:`kbcore.program_text.inner`); None is
    ``KB_PROGRAM_TEXT``. What Claude writes is never cut: there they are a quotation."""
    kind = obj.get("type") or obj.get("role")
    cut = not notices and (settings.kb_program_text if cut is None else cut)
    if kind == "attachment":
        note = obj.get("attachment")
        if not isinstance(note, dict) or note.get("type") != "queued_command":
            return ""
        spoken = note.get("commandMode") in _SPOKEN_MODES
        return _blocks(note.get("prompt"), notices, cut) if spoken else ""
    if not isinstance(kind, str) or kind not in roles:
        return ""
    message = obj.get("message")
    message = message if isinstance(message, dict) else obj
    words = _blocks(message.get("content"), notices, cut and kind != "assistant")
    parts = (words, _dialog(obj.get("toolUseResult")))
    return "\n".join(part for part in parts if part)


def _blocks(content: Any, notices: bool, cut: bool = False) -> str:
    """The text blocks of a message. Tool calls, tool results and images are left out."""
    if isinstance(content, list):
        content = "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") in (None, "text")
            and isinstance(block.get("text"), str)
            and block["text"].strip()
        )
    if not isinstance(content, str):
        return ""
    text = content.strip()
    words = program_text.inner(text).strip() if cut else text
    if words.startswith(_NOTICE) and not notices:  # with the cut also behind a warning
        report = program_text.report(text)
        words = program_text.inner(report).strip() if cut else report
    return words


class Answered(NamedTuple):
    """One question of a dialog with the answer of the person who was asked."""

    place: int  # of the question in its dialog, counted from 1
    question: str
    answer: str  # several choices are one text, with commas
    labels: tuple[str, ...]  # of all options that were offered
    meanings: tuple[str, ...]  # what the chosen options stood for
    note: str  # typed beside the answer, or empty
    typed: bool  # the answer holds words of the person's own, alone or beside a chosen option
    text: str  # all of it, as :func:`record_text` gives it


def speaks_of_a_login(text: str) -> bool:
    """Whether ``text`` holds a word for a credential, in whatever meaning."""
    return _ASKS_SECRET.search(text) is not None or _LOGIN.search(text) is not None


def _is_a_login(question: str, typed: str) -> bool:
    """Whether what somebody typed into a dialog is a credential, as far as its form and the words
    in it and in the question tell. To a question about a password one word is enough."""
    about = f"{question}\n{typed}"
    named = _ASKS_SECRET.search(about) or _BESIDE.search(about)
    return bool(
        (named and _LIKE_A_PASSWORD.search(typed))
        or (_PIN.search(about) and _LIKE_A_PIN.search(typed))
        or (_ASKS_SECRET.search(question) and re.fullmatch(r"\S{6,}", typed))
    )


def answered(result: Any) -> list[Answered]:
    """The answered questions of a dialog (the ``toolUseResult`` of its record), word for word,
    so that an extracted quote can still be checked against them. With an answer goes what the
    chosen options stood for, and a note that was typed beside it."""
    if not isinstance(result, dict):
        return []
    questions, answers = result.get("questions"), result.get("answers")
    notes = result.get("annotations")
    if not isinstance(questions, list) or not isinstance(answers, dict):
        return []
    out = []
    for place, asked in enumerate(questions, 1):
        question = asked.get("question") if isinstance(asked, dict) else None
        answer = answers.get(question) if isinstance(question, str) else None
        if not isinstance(answer, str) or not answer.strip():
            continue
        offered = asked.get("options")
        options = [
            option
            for option in (offered if isinstance(offered, list) else [])
            if isinstance(option, dict) and isinstance(option.get("label"), str)
        ]
        chosen, typed = _chosen(answer, options, asked.get("multiSelect") is not False)
        meanings = tuple(str(o["description"]) for o in chosen if o.get("description"))
        beside = notes.get(question) if isinstance(notes, dict) else None
        note = str(beside.get("notes") or "") if isinstance(beside, dict) else ""
        note = note if note.strip() else ""
        if typed and _is_a_login(question, answer):
            answer = _HIDDEN
        if note and _is_a_login(f"{question}\n{answer}", note):
            note = _HIDDEN
        lines = [f"Question: {question}", f"{_ANSWER}{answer}", *(f"({m})" for m in meanings)]
        lines += [f"Note: {note}"] if note else []
        labels = tuple(o["label"] for o in options)
        text = "\n".join(lines)
        out.append(Answered(place, question, answer, labels, meanings, note, typed, text))
    return out


def _chosen(
    answer: str, options: list[dict[str, Any]], several: bool
) -> tuple[list[dict[str, Any]], bool]:
    """The options that were chosen, and whether the answer holds other words too. One choice is
    the label itself. Several come as one text with commas, in which the longest label is looked
    for first: another one can stand in it ("Yes" in "Yes, and restart")."""
    if not several:
        chosen = [option for option in options if option["label"] == answer][:1]
        return chosen, not chosen
    rest, places = f", {answer}, ", []
    for place in sorted(range(len(options)), key=lambda n: -len(options[n]["label"])):
        label = f", {options[place]['label']}, "
        if label in rest:
            rest = rest.replace(label, ", ", 1)
            places.append(place)
    return [options[place] for place in sorted(places)], bool(rest.strip(", "))


def _dialog(result: Any) -> str:
    return "\n\n".join(a.text for a in answered(result))


def without_question(quote: str) -> str:
    """The answers in a quote from a dialog; any other quote as it is. A question is often
    phrased like a plan ("which port should be used?"), and so is the text of an option, but
    what was answered is a decision."""
    answers = [ln for ln in quote.split("\n") if ln.startswith(_ANSWER)]
    return "\n".join(answers) if answers else quote
