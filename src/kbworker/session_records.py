"""kbworker.session_records — what ONE record of a Claude Code transcript says.

The format is Claude Code's own and is not documented; the shapes below were read from real
transcripts (2026-12-23). Three kinds of record hold words that a person or an agent wrote:

- ``user`` and ``assistant``: the text blocks of the message.
- ``user`` with ``toolUseResult.answers``: a question dialog. The answers come back as the
  result of a tool, so the text blocks do not hold them, and nobody else wrote them down.
- ``attachment`` of type ``queued_command``: what arrived WHILE the session was working: a
  message the person typed, the report of an agent, a message from another session. The same
  text between two turns is an ordinary ``user`` record.

Everything else is machinery: tool calls and their results, file snapshots, settings. So are
the notices about background commands: only the report of an agent is read (:func:`_report`).
"""

from __future__ import annotations

import re
from typing import Any

#: A piece of a transcript in which nobody said anything is a few KB of bookkeeping (19 in three
#: weeks, the largest 6 KB). In a larger one the words are there and this module missed them.
SILENT_MAX_CHARS = 100_000
#: Of every real piece over 1 MB at least 0.3 percent was words. Under this it counts as silent.
FEW_WORDS = 0.001

#: What arrives while a session works: a message (typed, or from another session) or the report
#: of a background task. Other modes are commands for the program itself.
_SPOKEN_MODES = ("prompt", "task-notification")
_NOTICE = "<task-notification>"
_RESULT = re.compile(r"<result>(.*)</result>", re.DOTALL)
_SUMMARY = re.compile(r"<summary>(.*?)</summary>", re.DOTALL)
_ANSWER = "Answer: "
#: A question that asks for a credential. The scrubber knows one by its form or by the word
#: before it, and here that word stands in another line.
_ASKS_SECRET = re.compile(r"pass(?:word|phrase|code)|secret|api.?key|access.?token", re.IGNORECASE)


def record_text(obj: dict[str, Any], roles: frozenset[str], *, notices: bool = False) -> str:
    """The words in one transcript record; empty for machinery. ``roles`` are the record
    types that count as conversation. ``notices`` keeps the program's notices whole, as they
    were read until 2026-12-24: a repair that looks up an old quote needs that text."""
    kind = obj.get("type") or obj.get("role")
    if kind == "attachment":
        note = obj.get("attachment")
        if not isinstance(note, dict) or note.get("type") != "queued_command":
            return ""
        spoken = note.get("commandMode") in _SPOKEN_MODES
        return _blocks(note.get("prompt"), notices) if spoken else ""
    if not isinstance(kind, str) or kind not in roles:
        return ""
    message = obj.get("message")
    message = message if isinstance(message, dict) else obj
    parts = (_blocks(message.get("content"), notices), _dialog(obj.get("toolUseResult")))
    return "\n".join(part for part in parts if part)


def _blocks(content: Any, notices: bool) -> str:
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
    return _report(text) if text.startswith(_NOTICE) and not notices else text


def _report(notice: str) -> str:
    """An agent's report without its envelope. Empty for the other notices of the program: a
    command that ended, or an ``<event>``, which is a line that a watched command printed and
    therefore tool output, whatever it says."""
    found = _RESULT.search(notice)
    if found is None or "<event>" in notice[: found.start()]:
        return ""
    title = _SUMMARY.search(notice, 0, found.start())
    parts = (title[1].strip() if title else "", found[1].strip())
    return "\n".join(part for part in parts if part)


def _dialog(result: Any) -> str:
    """The questions of a dialog with the answers of the person who was asked, word for word,
    so that an extracted quote can still be checked against them. With an answer goes what the
    chosen options stood for, and a note that was typed beside it."""
    if not isinstance(result, dict):
        return ""
    questions, answers = result.get("questions"), result.get("answers")
    notes = result.get("annotations")
    if not isinstance(questions, list) or not isinstance(answers, dict):
        return ""
    out = []
    for asked in questions:
        question = asked.get("question") if isinstance(asked, dict) else None
        answer = answers.get(question) if isinstance(question, str) else None
        if not isinstance(answer, str) or not answer.strip():
            continue
        offered = asked.get("options")
        chosen = [  # several choices come as one text, with commas
            option
            for option in (offered if isinstance(offered, list) else [])
            if isinstance(option, dict) and f", {option.get('label')}, " in f", {answer}, "
        ]
        if not chosen and _ASKS_SECRET.search(question) and re.fullmatch(r"\S{6,}", answer):
            answer = "[REDACTED:answer]"
        lines = [f"Question: {question}", f"{_ANSWER}{answer}"]
        lines += [f"({o['description']})" for o in chosen if o.get("description")]
        note = notes.get(question) if isinstance(notes, dict) else None
        if isinstance(note, dict) and str(note.get("notes") or "").strip():
            lines.append(f"Note: {note['notes']}")
        out.append("\n".join(lines))
    return "\n\n".join(out)


def without_question(quote: str) -> str:
    """The answers in a quote from a dialog; any other quote as it is. A question is often
    phrased like a plan ("which port should be used?"), and so is the text of an option, but
    what was answered is a decision."""
    answers = [ln for ln in quote.split("\n") if ln.startswith(_ANSWER)]
    return "\n".join(answers) if answers else quote
