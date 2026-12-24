"""kbcore.project_guide — what a stranger has to know to read a project's sessions (PLAN.md §7.2).

At most ten lines: what the project is, which words need explaining, what is worth keeping and
what is only the state of a day. The models that read the project's texts get it with their
instructions (:mod:`kbcore.guide_prompt`). Only the owner writes one, because it decides which
notes a project gets. Whoever may read the project may read its guide.
"""

from __future__ import annotations

import logging
from datetime import datetime

from pydantic import BaseModel

from kbcore import read_mask, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.ingest import normalize
from kbcore.render import one_line
from kbcore.scrub import scrub
from kbcore.summary_need import HOOK_TOOLS

logger = logging.getLogger("kbcore.project_guide")

#: Read at one glance, and short enough that a session is cut without a look at it: a full
#: window with the longest guide still fits into the context of a model (kbworker.windows).
MAX_LINES = 10
MAX_CHARS = 1000

#: How the access log calls a note that a session opened, and one that it was only shown.
OPENED = "mcp.kb_get"
SHOWN = ("mcp.kb_search", *HOOK_TOOLS)
#: So much of a note's text is enough to see what it is about.
EXCERPT = 300


class Guide(BaseModel):
    text: str = ""  # "" = the project has none
    set_at: datetime | None = None


class UsedNote(BaseModel):
    item_id: int
    type: str
    trust: str
    title: str
    text: str
    opened: int
    shown: int


def _missing(project: str) -> str:
    return f"project {project!r} does not exist"


def set_guide(project: str, text: str | None) -> Guide:
    """Store ``text`` as the guide of ``project`` and return it as stored; None takes the guide
    away. Owner only.

    A text that the scrubber would change is refused instead of cleaned: what is stored must be
    what its author wrote. The error names the kind of credential, never the value. The same text
    once more changes nothing: it stands since it was first stored."""
    scope.require_owner("changing a project's guide")
    if text is not None:
        text = normalize(text)
        lines = len(text.splitlines())
        if not text:
            raise InvalidOperation("a guide needs a text")
        if lines > MAX_LINES or len(text) > MAX_CHARS:
            raise InvalidOperation(
                f"a guide has at most {MAX_LINES} lines and {MAX_CHARS} characters; "
                f"this text has {lines} and {len(text)}"
            )
        clean, found = scrub(text)
        if clean != text:
            raise InvalidOperation(
                f"a guide is stored word for word, but the scrubber would change this text: "
                f"{', '.join(found) or 'the mark of a hidden secret'}"
            )
    with transaction() as conn:
        row = conn.execute(
            "UPDATE projects SET guide = %(text)s, guide_at = CASE "
            "WHEN guide = %(text)s THEN guide_at WHEN %(text)s::text IS NOT NULL THEN now() END "
            "WHERE name = %(project)s RETURNING guide_at",
            {"text": text, "project": project},
        ).fetchone()
    if row is None:
        raise NotFound(_missing(project))
    return Guide(text=text or "", set_at=row[0])


@read_mask.masked
def get(project: str) -> Guide:
    """The guide of ``project``. One that the caller may not read looks like a missing one."""
    scope.assert_readable(project, _missing(project))
    with connect() as conn:
        row = conn.execute(
            "SELECT guide, guide_at FROM projects WHERE name = %s", (project,)
        ).fetchone()
    if row is None:
        raise NotFound(_missing(project))
    return Guide(text=row[0] or "", set_at=row[1])


def for_prompt(project: str) -> str:
    """The guide for the models that read a text of ``project``: "" when it has none, and with
    KB_PROJECT_GUIDES=false.

    Never raises. A guide helps to read a text, and a text is read without one as well."""
    if not settings.kb_project_guides:
        return ""
    try:
        return get(project).text
    except NotFound:
        return ""  # its first text: the registry does not know it yet
    except Exception:  # noqa: BLE001 — see above
        logger.warning("no guide for the texts of %s: it cannot be read", project, exc_info=True)
        return ""


def draft(project: str, limit: int = 40) -> list[UsedNote]:
    """What a guide can be written from: the project's notes in use that sessions opened most,
    then those that they were shown most. Owner only.

    The texts are cut after the mask: half a token has no shape that a rule knows."""
    scope.require_owner("a draft for a guide")
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT i.id, i.type, COALESCE(s.trust, 'verified'), i.title, i.body,
                   count(*) FILTER (WHERE a.tool = %(opened)s) AS opened,
                   count(*) FILTER (WHERE a.tool <> %(opened)s) AS shown
              FROM items i JOIN access_log a ON a.item_id = i.id AND a.tool = ANY(%(used)s)
              LEFT JOIN sources s ON s.id = i.source_id
             WHERE i.project = %(project)s AND i.status = 'active'
               AND i.type NOT IN ('summary', 'report')
             GROUP BY i.id, s.id
             ORDER BY opened DESC, shown DESC, i.id DESC
             LIMIT %(limit)s
            """,
            {"opened": OPENED, "used": [OPENED, *SHOWN], "project": project, "limit": limit},
        ).fetchall()
    notes = read_mask.hidden(
        [
            UsedNote(
                item_id=id_, type=kind, trust=trust, title=title, text=body, opened=n, shown=seen
            )
            for id_, kind, trust, title, body, n, seen in rows
        ]
    )
    for note in notes:
        note.title, note.text = one_line(note.title), one_line(note.text)[:EXCERPT]
    return notes
