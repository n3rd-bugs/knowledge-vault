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
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from kbcore import program_text, typed_login
from kbcore.config import settings

#: A piece of a transcript in which nobody said anything is a few KB of bookkeeping (19 in three
#: weeks, the largest 6 KB). In a larger one the words are there and this module missed them.
SILENT_MAX_CHARS = 100_000
#: Of every real piece over 1 MB at least 0.3 percent was words. Under this it counts as silent.
#: A smaller one only without any word: the copy of a chat begins with 100 to 200 KB of lists,
#: thinking and first steps around two short sentences.
FEW_WORDS = 0.001
FEW_WORDS_FROM = 1_000_000
#: What Claude Code writes down about its own requests to the model, since December 2026. It
#: repeats what stands in the records of the talk, and is a quarter of all new text.
_REQUESTS = re.compile(
    r'^\{"type":"(?:api-request(?:-[a-z]+)*|call-started|data-flow-records|cost-state)"[^\n]*\n?',
    re.MULTILINE,
)


#: In the record of what a tool returned: a file, a list, a picture.
_RETURNED = '"type":"tool_result"'


def chars_with_words(raw: str) -> int:
    """How large the part of a transcript is in which words can stand. A copy of a chat (/fork, a
    switch of accounts) begins with a megabyte about its first request and a few words, and one
    that looked at 200 pictures held 22 MB of them beside 16,000 characters of talk. Any kind of
    record that is not known here counts: the words may have moved there."""
    size = len(raw) - sum(m.end() - m.start() for m in _REQUESTS.finditer(raw))
    at = raw.find(_RETURNED)
    while at >= 0:
        start = raw.rfind("\n", 0, at) + 1
        end = raw.find("\n", at) + 1 or len(raw)
        if not _REQUESTS.match(raw, start):  # one that repeats the result is gone already
            size -= end - start
        at = raw.find(_RETURNED, end)
    return size


#: What arrives while a session works: a message (typed, or from another session) or the report
#: of a background task. Other modes are commands for the program itself.
_SPOKEN_MODES = ("prompt", "task-notification")
_NOTICE = program_text.NOTICE
_ANSWER = "Answer: "
#: Whose words a record holds (:func:`speaker`).
PERSON, CLAUDE, AGENT, SESSION, SUMMARY, PROGRAM = (
    "person",
    "claude",
    "agent",
    "session",
    "summary",
    "program",
)
#: A dialog has at most four questions. In a made-up record with thousands all of them would stand
#: beside each one: a record of 1 MB took 6 GB.
_BESIDE_MAX = 10
#: How a text of the program itself begins, where no mark of the record says so. What the editor
#: puts in front of a typed message (``<ide_opened_file>``, ``<ide_selection>``) is not here.
_OF_THE_PROGRAM = re.compile(rf"\s*(?:<(?:{program_text.COMMAND_TAGS})>|\[Request interrupted)")


def records(data: bytes) -> Iterator[dict[str, Any]]:
    """The records of a piece of a transcript, in their order. A line that does not parse costs
    only itself: one that was cut at the end of the piece or is only half written, one with a
    number of 5,000 digits (ValueError), one that is nested 50,000 deep (RecursionError)."""
    for _, obj in numbered_records(data):
        yield obj


def numbered_records(data: bytes) -> Iterator[tuple[int, dict[str, Any]]]:
    """Keep the line number so the night knows which piece held the record."""
    for number, line in enumerate(data.split(b"\n")):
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
            yield number, obj


def record_time(stamp: object, arrived: datetime) -> datetime:
    """Use arrival for a broken clock. A date far ahead would keep a note young for years."""
    try:
        at = datetime.fromisoformat(stamp)  # type: ignore[arg-type]
        at = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError):
        return arrived
    return at if at < arrived + timedelta(days=1) else arrived  # a clock may be a little fast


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
    around: str  # what else was written there: the header, the options, questions for a login


def answered(result: Any) -> list[Answered]:
    """The answered questions of a dialog (the ``toolUseResult`` of its record), word for word,
    so that an extracted quote can still be checked against them. With an answer goes what the
    chosen options stood for, and a note that was typed beside it. A login that somebody typed is
    left out (:mod:`kbcore.typed_login`)."""
    if not isinstance(result, dict):
        return []
    questions, answers = result.get("questions"), result.get("answers")
    notes = result.get("annotations")
    if not isinstance(questions, list) or not isinstance(answers, dict):
        return []
    texts = [asked.get("question") for asked in questions if isinstance(asked, dict)]
    asked_in_all = Counter(t for t in texts if isinstance(t, str))
    for_a_login = [t for t in texts if isinstance(t, str) and typed_login.asks_for_one(t)]
    for_a_login = for_a_login[:_BESIDE_MAX]
    out = []
    for place, asked in enumerate(questions, 1):
        question = asked.get("question") if isinstance(asked, dict) else None
        answer = answers.get(question) if isinstance(question, str) else None
        if not isinstance(answer, str) or not answer.strip() or asked_in_all[question] > 1:
            continue  # two questions can read the same once their amounts are out
        offered = asked.get("options")
        options = [
            option
            for option in (offered if isinstance(offered, list) else [])
            if isinstance(option, dict) and isinstance(option.get("label"), str)
        ]
        labels = tuple(o["label"] for o in options)
        chosen, typed = _chosen(answer, options, asked.get("multiSelect") is not False)
        # Two options can read the same as well. Then nobody knows which one was chosen.
        chosen = [o for o in chosen if labels.count(o["label"]) == 1]
        meanings = tuple(str(o["description"]) for o in chosen if o.get("description"))
        beside = notes.get(question) if isinstance(notes, dict) else None
        note = str(beside.get("notes") or "") if isinstance(beside, dict) else ""
        note = note if note.strip() else ""
        header = str(asked.get("header") or "")
        offers = [f"{o['label']}: {o.get('description') or ''}" for o in options]
        around = "\n".join([header, *offers, *(q for q in for_a_login if q != question)])
        if typed:
            answer = typed_login.without_logins(f"{header}\n{question}", around, answer)
        note = typed_login.without_logins(f"{header}\n{question}\n{answer}", around, note)
        lines = [f"Question: {question}", f"{_ANSWER}{answer}", *(f"({m})" for m in meanings)]
        lines += [f"Note: {note}"] if note else []
        text = "\n".join(lines)
        out.append(Answered(place, question, answer, labels, meanings, note, typed, text, around))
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
