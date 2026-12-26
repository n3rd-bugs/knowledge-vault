"""kbcore.scrub_lines — the scrub of a queue row, which must leave its JSON lines whole.

A transcript arrives as raw JSON lines and is scrubbed as text, which is also what is stored
and hashed. When a marker takes the place of something outside a string (a secret of digits
only, where it stands as a number), the line no longer parses, and the drain drops it with the
whole message in it. Such a line is scrubbed value by value here and written again. Every other
line stays exactly what :func:`kbcore.scrub.scrub` makes of it, so the hash of a row changes
only where it must.
"""

from __future__ import annotations

import json
from typing import Any

from kbcore.scrub import SECRET_PATTERNS, Rules, merge_redactions, scrub, scrub_value
from kbcore.scrub_rules import PRIVATE_KEY
from kbcore.unicode_safe import clean as without_lone_surrogates

_dumps = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
_SHORTEST = 6  # no rule matches less text than this


def scrub_lines(text: str, rules: Rules = SECRET_PATTERNS) -> tuple[str, dict[str, int]]:
    """:func:`kbcore.scrub.scrub`, but a line that was JSON before is JSON afterwards."""
    clean, redactions = scrub(text, rules=rules)
    if clean == text:
        return clean, redactions
    before, after = text.split("\n"), clean.split("\n")
    if len(before) != len(after):  # a private key in plain text went from many lines to one
        before = PRIVATE_KEY.sub("[REDACTED:private_key]", text.replace("\x00", "")).split("\n")
    if len(before) != len(after):
        return clean, redactions
    for i, (old, new) in enumerate(zip(before, after, strict=True)):
        if old == new or _parsed(new) is not None or (record := _parsed(old)) is None:
            continue
        found: dict[str, int] = {}
        try:
            whole = _dumps(_scrubbed(record, found, rules))
        except RecursionError:  # nested a thousand deep: no message, and `new` is safe
            continue
        after[i] = without_lone_surrogates(whole) if found else old
        _recount(redactions, scrub(old, rules=rules)[1], found)
    return "\n".join(after), redactions


def _parsed(line: str) -> Any:
    """The line's JSON value; None when it has none (a bare ``null`` holds nothing to keep)."""
    try:
        return json.loads(line)
    except (ValueError, RecursionError):
        return None


def _scrubbed(node: Any, found: dict[str, int], rules: Rules, key: str = "") -> Any:
    """``node`` with every key and every value scrubbed. ``scrub_tree`` leaves keys and numbers
    as they are; here nothing of the original line may come through unread."""
    if isinstance(node, dict):
        return {_text(k, found, rules): _scrubbed(v, found, rules, k) for k, v in node.items()}
    if isinstance(node, list):
        texts = "\n".join(v for v in node if isinstance(v, str))
        if PRIVATE_KEY.search(texts):  # a key as a list of its lines: no line says what it is
            node = [texts, *(v for v in node if not isinstance(v, str))]
        return [_scrubbed(v, found, rules) for v in node]
    if isinstance(node, str):
        return _text(node, found, rules, key)
    if node is None or isinstance(node, bool):
        return node
    number = _text(str(node), found, rules)
    return node if number == str(node) else number


def _text(value: str, found: dict[str, int], rules: Rules, key: str = "") -> str:
    return value if len(value) < _SHORTEST else scrub_value(value, found, key, rules=rules)


def _recount(total: dict[str, int], wrong: dict[str, int], right: dict[str, int]) -> None:
    for label, n in wrong.items():
        total[label] = total.get(label, 0) - n
    merge_redactions(total, right)
    for label in [k for k, n in total.items() if n <= 0]:
        del total[label]
