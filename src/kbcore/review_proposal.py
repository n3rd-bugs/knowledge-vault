"""kbcore.review_proposal — what the web proposed as a replacement, carried out at promotion.

A contributor's correction waits as a pending item beside the one it corrects
(:func:`kbcore.web_write.supersede_for_review`), and promoting it retires that item in the same
transaction. The item may have been replaced meanwhile, by the first of two proposals for
example. Then nothing is changed, but the text must not be lost with it: every other path
refuses it as duplicate content. So the owner may name another item for it to replace.
"""

from __future__ import annotations

from typing import Any

import psycopg

from kbcore import retired
from kbcore.errors import InvalidOperation
from kbcore.supersede import supersede


def carry_out(
    conn: psycopg.Connection,
    queue_id: int,
    new_id: int,
    detail: dict[str, Any],
    replaces: int | None,
) -> None:
    """Replace the item that the row's proposal names, or ``replaces``, by ``new_id``, inside
    the caller's transaction. A row without a proposal only accepts ``replaces=None``."""
    proposed = detail.get("proposed_supersede")
    if proposed is None:
        if replaces is not None:
            raise InvalidOperation(f"queue row {queue_id} proposes no replacement")
        return
    old_id = int(proposed) if replaces is None else replaces
    reason = detail.get("supersede_reason") or "review: promoted proposed supersession"
    try:
        supersede(old_id, new_item_id=new_id, reason=reason, conn=conn)
    except InvalidOperation as refused:
        raise InvalidOperation(
            f"{refused}. Nothing was changed. To replace another item with this text: kb review "
            f"promote {queue_id} --replaces {retired.successor(conn, old_id) or '<item>'}"
        ) from refused
