"""kbcore.read_mask — hide credentials when stored text is shown (PLAN.md §5.3).

Text is scrubbed when it is stored, with the rules of that day. A later rule does not reach
it, and a body is never edited, so an old item still holds what the rules know by now. Every
function that builds a result for a reader is therefore wrapped in :func:`masked`, which
covers MCP, REST, the web page and the CLI at once.

The marker is ``[HIDDEN:label]``, not the ``[REDACTED:label]`` of stored text, so that the
owner can tell the two apart: the database, the dumps and ``kb_read_raw`` still hold this one
(``kb scrub-audit`` finds it).
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from typing import Any, ParamSpec, TypeVar

from pydantic import BaseModel

from kbcore.models import SearchHit
from kbcore.scrub import HIDDEN, scrub, scrub_value
from kbcore.scrub_rules import NEXT_TEXT

_P = ParamSpec("_P")
_R = TypeVar("_R")

# How far a text is read past the end of an excerpt, so that a secret that crosses the cut is
# seen whole: the longest token has 2 KB, and a private key is known by its first lines.
MARGIN = 4096
# So many entries of a list are scanned at once. The review queue can hold tens of thousands
# of rows, and one hit must not cost a scan of each.
_BLOCK = 200


def masked(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Decorator: what ``fn`` returns (models, lists and dicts of them) passes :func:`hidden`."""

    @functools.wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        return hidden(fn(*args, **kwargs))

    return wrapper


def hidden(value: _R, key: str = "") -> _R:
    """``value`` with every credential in its texts hidden. The same object comes back when it
    holds none, which is the usual case and costs one scan over all its texts together."""
    out: Any = value
    if isinstance(value, (list, tuple)) and len(value) > _BLOCK:
        blocks = [value[i : i + _BLOCK] for i in range(0, len(value), _BLOCK)]
        clean = [hidden(block) for block in blocks]
        if all(new is old for new, old in zip(clean, blocks, strict=True)):
            return value
        return type(value)(v for block in clean for v in block)
    if not scrub(NEXT_TEXT.join(_texts(value, key)), HIDDEN)[1]:
        return value
    if isinstance(value, str):
        out = scrub_value(value, {}, key, HIDDEN)
    elif isinstance(value, BaseModel):
        out = value.model_copy(update={name: hidden(part, name) for name, part in value})
    elif isinstance(value, dict):
        out = {hidden(k): hidden(v, str(k)) for k, v in value.items()}
    elif isinstance(value, (list, tuple)):
        out = type(value)(hidden(v) for v in value)
    return out


def excerpts(hits: list[SearchHit], limit: int) -> list[SearchHit]:
    """``hits`` with their secrets hidden and their snippets cut to ``limit`` characters, in
    this order: a cut through a token would leave half of it in no shape that a rule knows."""
    for hit in hits:
        if len(hit.snippet) == limit + MARGIN:  # the query cut it here, perhaps through one
            hit.snippet = (hit.snippet.rsplit(None, 1) or [""])[0]
    hits = hidden(hits)
    for hit in hits:
        hit.snippet = hit.snippet[:limit]
    return hits


def _texts(value: object, key: str = "") -> Iterator[str]:
    """Every text in ``value``, a value of an object behind its key (see ``scrub_value``)."""
    if isinstance(value, str):
        yield f'"{key}": "{value}' if key else value
    elif isinstance(value, BaseModel):
        for name, part in value:
            yield from _texts(part, name)
    elif isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from _texts(v, str(k))
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _texts(v)
