"""kbcore.supersede — supersession without loss (DATA-2, PLAN.md §5.5).

Old items are never edited or deleted: the old row flips to
``status='superseded'``, points at its replacement, and a ``supersedes``
relation records the edge (Invariant 1/5).
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from kbcore import retired, scope, scrub_amounts
from kbcore.db import transaction
from kbcore.errors import AlreadySuperseded, DuplicateContent, InvalidOperation, NotFound
from kbcore.ingest import _as_utc, ingest_in
from kbcore.scrub import scrub

logger = logging.getLogger("kbcore.supersede")

#: What an item's meta says about its OLD text: the quote behind it and how that was repaired,
#: the names in it that exist nowhere, the secrets taken out of it, why it was archived, that
#: the owner brought it back, and that it holds their own words (kbcore.answers): a correction
#: must not pass for them.
_ABOUT_THE_TEXT = (
    "redactions",
    "quote",
    "quote_repair",
    "unresolved_refs",
    "archived",
    "unarchived",
    "restored",
    "said_by",
    "said_at",
    "dialog",
)
#: What the nightly notes on a topic summary (consolidation.create_summary).
_ABOUT_A_SUMMARY = ("topic", "consolidation", "extractor", "source_ids", "source_trust")


def inherited(type_: str, meta: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """``(type, meta)`` that a correction inherits from the item it corrects.

    Anchors and provenance go along; what described the old text does not. A corrected topic
    summary becomes a note with the topic's tag: the next refresh reads that as a source,
    where it would replace or ignore another summary.
    """
    left_behind = _ABOUT_THE_TEXT
    if type_ == "summary":
        type_, left_behind = "note", _ABOUT_THE_TEXT + _ABOUT_A_SUMMARY
    return type_, {k: v for k, v in (meta or {}).items() if k not in left_behind}


def supersede(
    old_id: int,
    *,
    new_item_id: int | None = None,
    new_body: str | None = None,
    title: str | None = None,
    reason: str,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    conn: psycopg.Connection | None = None,
) -> int:
    """Supersede *old_id* with an existing item or a new body. Returns the new item id.

    On the ``new_body`` path the replacement keeps the old title unless ``title`` is given;
    :func:`inherited` says what else it keeps. A duplicate is refused while the copy it was
    folded into lives on, because that text would stay as it is; when no copy is left, the
    correction brings the fact back. ``conn`` runs this inside the caller's transaction
    (:func:`kbcore.review.promote`).

    Valid-time (WP1): the MANDATED correction path must not erase a fact's validity
    window. On the ``new_body`` path the replacement INHERITS the old item's
    valid_from/valid_to by default; an explicit ``valid_from``/``valid_to`` OVERRIDES
    that (world-changed correction). On the ``new_item_id`` path the existing item's
    own interval governs, untouched. Whenever the replacement's start is NEWLY set
    (explicit override, or the new item's own valid_from) and the old row is still
    open (valid_to IS NULL), the old row's validity window is CLOSED at that start
    (Zep/SQL:2011 validity-window close, NOT a body edit — items.body stays
    immutable).

    DEFAULT-CLOSE (strat-5, survey ADOPT #1, 2026-08-21): when NO interval
    information exists at all — ``new_body`` with neither ``valid_from`` nor
    ``valid_to``, or ``new_item_id`` whose item carries no ``valid_from`` — and
    the old row's window is OPEN, the old row's ``valid_to`` is closed at the
    SUPERSESSION INSTANT and its meta gains ``valid_time =
    'inferred_transaction_time'`` so an inferred close is always
    distinguishable from an asserted one. This does NOT erase the fact's
    window: the correction-semantics inheritance above still carries the OLD
    window (including its openness) onto the live replacement — only the
    retired ROW's record is bounded, which is what makes every supersession
    ``as_of``-queryable (with ``include_superseded``) without returning retired
    text as still-current past its retirement. Same window-close mechanism as
    above: a status/interval flip on the old row, never a body edit
    (Invariant 1). One deliberate asymmetry: an inferred close that would
    precede a FUTURE-DATED old ``valid_from`` is skipped rather than rejected —
    transaction-time bookkeeping must not invert an asserted interval.
    """
    if (new_item_id is None) == (new_body is None):
        raise InvalidOperation("pass exactly one of new_item_id or new_body")
    if new_item_id is not None and (valid_from is not None or valid_to is not None):
        # An existing item already carries its own interval; overriding it here
        # would edit that item's window from a supersede call — reject instead of
        # silently ignoring the arguments.
        raise InvalidOperation("valid_from/valid_to apply only to the new_body path")
    title = (title or "").strip() or None
    if new_item_id is not None and title:
        raise InvalidOperation("title applies only to the new_body path")

    with transaction() if conn is None else nullcontext(conn) as conn:
        row = conn.execute(
            "SELECT project, type, title, tags, status, meta, valid_from, valid_to "
            "FROM items WHERE id = %s FOR UPDATE",  # lock the old row: serialize
            # concurrent supersedes so two callers can't both see 'active', both
            # mint a replacement, and split superseded_by/valid_to (review finding).
            (old_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"item {old_id} does not exist")
        project, type_, old_title, tags, status, old_meta, old_valid_from, old_valid_to = row
        # A withheld old item must be byte-identical to a missing one — gate readability
        # BEFORE writability, else assert_writable would leak the withheld project's NAME
        # (existence + project-name oracle over arbitrary old_ids). Mirrors the
        # new_item_id wall below and get_item's assert_readable.
        if not scope.project_readable(conn, project):
            raise NotFound(f"item {old_id} does not exist")
        # Readable now, so a write-rejection may safely name it (public-only instance:
        # cannot supersede an item in a non-public project). The SAVE capability gates
        # the FEATURE before the rw grant gates the ROW (tiered access, PLAN.md §10) —
        # per-principal-constant, so no target signal rides the ordering.
        scope.require_cap(scope.CAP_SAVE)
        scope.assert_writable(project)
        if status == "superseded":
            raise AlreadySuperseded(retired.describe(conn, old_id, "already superseded"))
        if status == "duplicate" and (heir := retired.successor(conn, old_id)):
            raise InvalidOperation(f"item {old_id} is a duplicate of item {heir}: correct that one")

        # The instant (if any) at which the OLD ROW stops being the current record:
        # a NEW start (explicit override or the new item's own valid_from) when one
        # is given, else — for an interval-less supersession of a still-open row —
        # the supersession instant itself, stamped 'inferred' (strat-5 default-close).
        close_from: datetime | None = None
        inferred_close = False
        if new_body is not None:
            type_, carried = inherited(type_, old_meta)
            repl_from = valid_from if valid_from is not None else old_valid_from
            repl_to = valid_to if valid_to is not None else old_valid_to
            new_item_id = ingest_in(
                conn,
                project,
                type_,
                title or old_title,
                new_body,
                kind="manual",
                trust="verified",
                tags=tags,
                meta=carried or None,
                valid_from=repl_from,
                valid_to=repl_to,
            )
            if new_item_id is None:
                raise DuplicateContent(
                    "replacement body duplicates existing content; pass new_item_id instead"
                )
            if valid_from is not None:
                close_from = _as_utc(valid_from)  # explicit new start → world changed
            elif valid_to is not None:
                # valid_to-only override records that the OLD fact stopped being
                # true at T. Close the old open window there too — otherwise the
                # old row stays open while the correction is closed, and an as_of>T
                # query returns the STALE superseded text and drops the correction
                # (inverted visibility; review finding). ingest_in already rejected
                # a valid_to <= old_valid_from, so this close is > old_valid_from.
                close_from = _as_utc(valid_to)
            elif old_valid_to is None:
                # No interval asserted anywhere and the old window is open: default-
                # close at the supersession instant (see docstring). The replacement
                # inherited the OPEN window above, so the fact's window survives on
                # the live row; only the retired record is bounded, and the meta
                # stamp below marks the bound as inferred, not asserted.
                close_from = datetime.now(UTC)
                inferred_close = True
        else:
            repl = conn.execute(
                "SELECT status, project, valid_from FROM items WHERE id = %s", (new_item_id,)
            ).fetchone()
            # A replacement the caller cannot read is indistinguishable from a
            # missing one — no existence/status oracle, no withheld id written onto
            # the visible item's superseded_by (review finding). Walls off both
            # public-only and grantee scope.
            if repl is None or not scope.project_readable(conn, repl[1]):
                raise NotFound(f"replacement item {new_item_id} does not exist")
            if repl[0] != "active":
                # Guards against supersession cycles and chains that end in a
                # non-active successor (review finding).
                raise InvalidOperation(
                    f"replacement item {new_item_id} is {repl[0]}; must be active"
                )
            close_from = repl[2]  # the new item's own start closes the old window
            if close_from is None and old_valid_to is None:
                # Interval-less successor over a still-open row: same default-close
                # as the new_body branch (the successor's own NULL/NULL interval is
                # untouched; only the retired row's record is bounded + stamped).
                close_from = datetime.now(UTC)
                inferred_close = True
        if new_item_id == old_id:
            raise InvalidOperation("an item cannot supersede itself")
        if close_from is not None:
            close_from = _as_utc(close_from)
        if (
            close_from is not None
            and old_valid_from is not None
            and old_valid_to is None
            and not inferred_close
            and close_from < old_valid_from
        ):
            # Strictly earlier would invert the old interval — the replacement cannot start
            # BEFORE the fact it supersedes began. Asked before the first change: a caller
            # with a transaction of its own may go on after the refusal.
            raise InvalidOperation(
                "replacement valid_from precedes the superseded item's valid_from"
            )

        conn.execute(
            """
            UPDATE items
            SET status = 'superseded', superseded_by = %s, supersede_reason = %s,
                updated_at = now()
            WHERE id = %s
            """,
            (new_item_id, scrub_amounts.out(project, scrub(reason)[0]), old_id),
        )
        # Auto-close the old validity window (world-changed semantics). Only when
        # the old fact was still open; a closed window is left as recorded.
        if close_from is not None and old_valid_to is None:
            # An inferred (transaction-time) close of a FUTURE-DATED fact would invert the
            # asserted interval, so the window stays open — bookkeeping never trumps an
            # asserted valid_from (see docstring).
            if old_valid_from is None or close_from > old_valid_from:
                # A strictly-later start SHRINKS the window: close the old row there.
                # EQUAL start is a same-window takeover — the window is unchanged, so
                # skip the close (closing AT the start would collapse it to an empty
                # interval, which ingest forbids). This is the mandated same-window
                # correction path (review finding); only strict inequality acts.
                if inferred_close:
                    # Stamp the close as inferred-from-transaction-time so it can
                    # never be mistaken for an asserted end of the fact's validity.
                    conn.execute(
                        "UPDATE items SET valid_to = %s, "
                        "meta = COALESCE(meta, '{}'::jsonb) || %s, updated_at = now() "
                        "WHERE id = %s",
                        (
                            close_from,
                            Jsonb({"valid_time": "inferred_transaction_time"}),
                            old_id,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE items SET valid_to = %s, updated_at = now() WHERE id = %s",
                        (close_from, old_id),
                    )
        conn.execute(
            """
            INSERT INTO relations (project, src_kind, src_id, rel, dst_kind, dst_id)
            VALUES (%s, 'item', %s, 'supersedes', 'item', %s)
            ON CONFLICT DO NOTHING
            """,
            (project, new_item_id, old_id),
        )
        scope.log_write(conn, old_id, "supersede")  # audit: attribute grantee writes
    return new_item_id
