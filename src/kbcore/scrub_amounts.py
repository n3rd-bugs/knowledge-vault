"""kbcore.scrub_amounts — amounts of money that a project does not want to have in the KB (§5.3).

The owner of a trading project sees their gains and losses in the chat, but does not want them
stored. For the projects in ``KB_AMOUNTS_OUT`` every number beside a word for rupees (``Rs``,
``PKR``, ``rupees``, the sign) becomes ``<amount>``. The word itself stays, and so do points,
prices, dates and all other numbers. :mod:`kbcore.amounts_in_text` finds them.

It is done where the words of a chat come in: a piece of a conversation
(:mod:`kbcore.queue_enqueue`, :mod:`kbworker.sessions`), of which the night makes its notes and
the search over what was said its passages; a note that a session saves or corrects itself
(:mod:`kbcore.ingest`); the words of a logged search. Documents stay as they are, and so does all
that came in before.

An amount is no secret. So it has a marker of its own, which nothing takes for that of a secret,
and a hash is always that of the text before: what is sent a second time is known again, whatever
the setting says by then.

What it cannot see is a number that stands alone, such as a table cell under the head "PKR".
"""

from __future__ import annotations

import json
from typing import Any

from kbcore import amounts_in_text
from kbcore.amounts_in_text import MARK
from kbcore.config import settings
from kbcore.unicode_safe import clean as without_lone_surrogates

#: Fields of a record that say which one it is and when it was written.
_STAYS = frozenset(
    ("uuid", "parentUuid", "id", "tool_use_id", "sessionId", "requestId", "timestamp")
)

_dumps = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode


def out(project: str | None, text: str) -> str:
    """``text`` as it may be stored for ``project``."""
    return amounts_in_text.without(text) if _named(project) else text


def logged(query: str) -> str:
    """The words of a search for the log. A search often names no project, so one project in the
    setting is enough."""
    return amounts_in_text.without(query) if settings.amounts_out else query


def from_lines(project: str, text: str) -> tuple[str, int]:
    """A piece of a conversation as it may be stored, and how many amounts went. Its lines are
    JSON and stay so; a line without an amount stays as it is, to the letter."""
    if not _named(project):
        return text, 0
    clean = "\n".join(_line(line) for line in text.split("\n"))
    return clean, clean.count(MARK) - text.count(MARK)


def from_bytes(project: str, raw: bytes) -> bytes:
    """The same for a transcript of this server, before its words are put together. There an
    answer stands on a line of its own, without the question that says what it is."""
    return (
        from_lines(project, raw.decode("utf-8", "replace"))[0].encode() if _named(project) else raw
    )


def _named(project: str | None) -> bool:
    names = settings.amounts_out
    return "*" in names or (project or "").strip().lower() in names


def _line(line: str) -> str:
    if line.lstrip()[:1] not in ("{", "["):
        return amounts_in_text.without(line)
    try:
        record = json.loads(line)
        clean = _tree(record)
        return line if clean == record else without_lone_surrogates(_dumps(clean))
    except ValueError:  # half a line, or plain text
        return amounts_in_text.without(line)
    except RecursionError:  # nested a thousand deep: no message
        return line


def _tree(node: Any, tells: bool = False) -> Any:
    """``node`` without its amounts. ``tells``: its key says that a number in it is one."""
    if isinstance(node, dict):
        return _record(node)
    if isinstance(node, list):
        return [_tree(v, tells) for v in node]
    if isinstance(node, str):
        return amounts_in_text.without_first(node) if tells else amounts_in_text.without(node)
    return MARK if tells and node and type(node) in (int, float) else node


def _record(node: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    picture = node.get("type") == "base64"  # where "Rs5" stands by chance
    for key, value in node.items():
        name = amounts_in_text.without(key)
        # A key can be the question of a dialog. One that names an amount itself ("The stop is
        # Rs 5,000. How many trades a day?") asks for something else.
        tells = MARK not in name and amounts_in_text.tells(name)
        bare, n = name, len(clean)
        while name in clean:  # "Rs 500" and "Rs 700" as keys
            name, n = f"{bare} ({n + 1})", n + 1
        kept = key in _STAYS or (picture and key == "data")
        clean[name] = value if kept else _tree(value, tells)
    return clean
