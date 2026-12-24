"""kbcore.session_question — does an answer of a session ask its reader something at the end?

No model reads it, so the rule goes by the form and cannot tell an offer ("Shall I clean up as
well?") from a question that holds up the work. A missed question is worse than one too many: a
session that waits for its owner stands still.
"""

from __future__ import annotations

import re

_CLOSING = r"[)\]\"'”’»*_.!?…]"
#: A question mark that ends a question, with what closes the sentence behind it. In a web address
#: the text goes on at once. So it does after the full-width mark, which stands in no address.
_MARK = re.compile(rf"(?:\uff1f|[?\u061f](?=\s|$|{_CLOSING})){_CLOSING}*")
#: Belongs to the paragraph above it: an item of a list and what is indented under it, a row of
#: a table, a quotation.
_BELOW = re.compile(r"\s|[|>]|[-*+•]\s|\(?(?:\d{1,2}|[A-Za-z])[.)]\s")
#: Asks nobody: a row of a table, a quotation (the draft of a letter), a heading.
_NO_QUESTION = re.compile(r"\s*[|>#]")
_BULLET = re.compile(r"^\s*[-*+•]\s+")
_FENCE = re.compile(r"\s*(`{3,}|~{3,})([^`]*)$")
_CODE = re.compile(r"`[^`\n]*`")


def question(answer: str) -> str:
    """What ``answer`` asks at its end, each question up to its question mark; empty if nothing.

    The question stands in the last paragraph, or in the one before it if the last one only
    adds a remark. A list, a table, a quotation or code goes with the paragraph above it: the
    choices with their question, the questions with their heading."""
    lines = [line for line in _outside_code(answer.replace("**", "")) if re.search(r"\w", line)]
    for _ in range(2):
        paragraph = []
        while lines:
            paragraph.append(lines.pop())
            if not _BELOW.match(paragraph[-1]):
                break
        asked = [text for line in reversed(paragraph) if (text := _asks(line))]
        if asked:
            return " ".join(asked)
    return ""


def _outside_code(answer: str) -> list[str]:
    """The lines of ``answer`` without its blocks of code. One that nothing closes is none: an
    answer is complete, so that is the last fence of a block that had another one inside."""
    lines: list[str] = []
    fence, begin = "", 0
    for line in answer.split("\n"):
        mark = _FENCE.match(line)
        if mark and not fence:
            fence, begin = mark[1], len(lines)
        elif mark and mark[1].startswith(fence) and not mark[2].strip():
            fence = ""
            del lines[begin:]
        else:
            lines.append(line)
    return lines


def _asks(line: str) -> str:
    """The line up to its last question; empty if it holds none."""
    if _NO_QUESTION.match(line):
        return ""
    without_code = _CODE.sub(lambda code: "x" * len(code[0]), line)
    ends = [mark.end() for mark in _MARK.finditer(without_code)]
    return _BULLET.sub("", line[: ends[-1]], count=1).strip() if ends else ""
