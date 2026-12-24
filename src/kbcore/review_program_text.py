"""kbcore.review_program_text — rejecting the old notes about the program's own sentences.

With ``KB_PROGRAM_TEXT`` the night makes no new ones and recall does not show the old ones
(:mod:`kbcore.program_text`), but every search still finds those. ``kb review bulk
--program-text`` archives them in one run of the owner. The rows go through the nightly's own
parts, as the suggested rejects do (:mod:`kbcore.review_bulk_rejects`), so that ``kb review
undo-auto --batch`` takes the run back.

Only ``wrapper`` notes are proposed. A note about where a session is reached stays: somebody may
search for just that. So does an answer of the owner (``meta.said_by``, :mod:`kbcore.answers`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from typing import Any

from kbcore import program_text, review, review_apply, scope
from kbcore.db import connect
from kbcore.errors import InvalidOperation
from kbcore.read_mask import masked
from kbcore.review_apply_rails import ACCESS_WINDOW_DAYS, Row
from kbcore.review_bulk_rejects import BulkResult

_LISTED = """
    SELECT i.id, i.project, i.title, i.body,
           (SELECT min(rq.id) FROM review_queue rq
             WHERE rq.item_id = i.id AND NOT rq.resolved AND rq.reason = 'unverified_extraction'),
           EXISTS (SELECT 1 FROM access_log a
                    WHERE a.item_id = i.id AND a.ts > now() - make_interval(days => %(days)s))
      FROM items i JOIN sources s ON s.id = i.source_id
     WHERE i.status = 'active' AND s.trust = 'unverified'
       AND i.type NOT IN ('summary', 'report')
       AND (%(project)s::text IS NULL OR i.project = %(project)s)
       AND (i.id = ANY(%(named)s)
            OR (length(i.body) <= %(short)s AND i.meta->>'said_by' IS NULL))
     ORDER BY i.id
"""


@masked
def listed(project: str | None = None, items: Collection[int] = ()) -> list[dict[str, Any]]:
    """Read-only: what a run would archive. That is every active, unverified note that only
    repeats the program's own sentences, and those that the owner names in ``items``, such as
    pages of a manual. Refused if one of these is anything but an active, unverified note."""
    scope.require_owner("review bulk --program-text")
    named = {int(i) for i in items}
    values = {
        "days": ACCESS_WINDOW_DAYS,
        "project": project,
        "short": program_text.SHORT_CHARS,
        "named": sorted(named),
    }
    with connect() as conn:
        rows = conn.execute(_LISTED, values).fetchall()
    names = ("item_id", "project", "title", "body", "queue_id", "accessed")
    notes = [
        dict(zip(names, row, strict=True))
        for row in rows
        if row[0] in named or program_text.about(row[2], row[3]) == "wrapper"
    ]
    if others := named - {note["item_id"] for note in notes}:
        raise InvalidOperation(
            f"not an active, unverified note{f' of {project}' if project else ''}: "
            f"{', '.join(map(str, sorted(others)))}"
        )
    return notes


def reject(notes: list[dict[str, Any]], batch: str) -> BulkResult:
    """Archive ``notes`` one by one, each change stamped with ``batch``. The stamp stands in the
    review row, so a note without an open one gets one. A note that somebody confirmed, replaced
    or archived since the list was made is left as it is and counted as failed."""
    scope.require_owner("review bulk --program-text")
    done: Counter[bool] = Counter()
    for note in notes:
        qid = note["queue_id"]
        if opened := qid is None:
            detail = {"program_text": {"minted": True}}
            qid = review.queue_review(note["item_id"], "unverified_extraction", detail)
        row = Row(qid, note["item_id"], "reject_noise", None, None, note["accessed"])
        archived = review_apply._apply_one(row, 0, batch, by="owner bulk")
        if opened and not archived:  # else it would ask for ever about a note that is confirmed
            review.resolve_review(qid, "program_text: nothing was changed")
        done[archived] += 1
    return BulkResult(archived=done[True], folded=0, kept=0, failed=done[False])
