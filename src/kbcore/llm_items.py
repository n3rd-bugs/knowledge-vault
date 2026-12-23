"""kbcore.llm_items — the items of a parsed extractor reply, in the shape the pipeline reads.

The request asks for JSON without a schema, so a model may write a body as a list of steps,
a value as a number, the tags as one string, or a single item without the list around it. The
code behind the parser calls string methods on these fields: one such item failed the whole
session, with the same seeds on every night, until the session was retired unread. This is
the one place that looks at the shape, for a reply that parsed and for one that was salvaged
(:mod:`kbcore.llm_json`).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The fields that say what an item is; anything with none of them is not one.
ITEM_KEYS = ("title", "body", "quote")
_SEPARATORS = {"type": " ", "title": " ", "body": "\n", "quote": "\n"}

#: This run's losses, copied into the drain report: items left out because their body cannot
#: be read as text, and windows where a model wrote JSON without items, also when asked again.
COUNTS: dict[str, int] = {"items_dropped": 0, "replies_without_items": 0}


class NoItems(ValueError):
    """The reply is JSON and says something, but not as items."""


def looks_like_item(obj: Any) -> bool:
    """At least one schema field — a `{"b": 2}` fished out of a body is not an item."""
    return isinstance(obj, dict) and any(k in obj for k in ITEM_KEYS)


def _text(value: Any, separator: str) -> str | None:
    """A field as text: a number written out, a list of such values joined. None for a shape
    that says nothing as text (an object, a truth value)."""
    if isinstance(value, str):
        return value
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        parts = [_text(v, separator) for v in value]
        return None if None in parts else separator.join(parts)
    return None


def _item(raw: Any) -> dict[str, Any] | None:
    """``raw`` with every field in its shape; None when it is no item or its body is lost.
    A title or quote in an unusable shape is only emptied: the quote gate then refuses the
    item where it is counted."""
    if not isinstance(raw, dict):
        return None
    item = dict(raw)
    for key, separator in _SEPARATORS.items():
        if item.get(key) is not None:
            item[key] = _text(item[key], separator)
    if raw.get("body") is not None and item["body"] is None:
        return None
    tags = item.get("tags")
    if isinstance(tags, str):
        item["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
    elif tags is not None and not isinstance(tags, list):
        item["tags"] = []
    return item


def items_of(data: Any) -> list[dict[str, Any]]:
    """The items of a parsed reply. ``{}``, ``{"items": null}``, an empty list and a bare value
    mean "nothing found"; one item without the list around it is a list of one. Raises
    :class:`NoItems` when the reply says something else, so that the model is asked once more.
    """
    if not isinstance(data, dict | list):
        return []
    found = data.get("items", data) if isinstance(data, dict) else data
    if not found:
        return []
    if looks_like_item(found):
        found = [found]
    items = [_item(raw) for raw in found] if isinstance(found, list) else []
    usable = [item for item in items if item is not None]
    if not usable:
        raise NoItems('the answer must be {"items": [...]} with one object per item')
    if lost := len(items) - len(usable):
        COUNTS["items_dropped"] += lost
        logger.warning("extractor reply: %d item(s) of %d unreadable, left out", lost, len(items))
    return usable


def nothing_found(model: str) -> list[dict[str, Any]]:
    """Asking again brought no item either. The window counts as read, as for an empty list: with
    fixed seeds a failure would repeat every night and retire the session with its later
    windows."""
    COUNTS["replies_without_items"] += 1
    logger.warning("extractor %s: JSON without items, also when asked again; none kept", model)
    return []
