"""kbcore.session_board — where every session stands, and which one waits for the owner.

Reads what :mod:`kbcore.session_state` kept, for the page ``/status``, ``kb status`` and the MCP
tool ``kb_status``. For the owner alone, because it shows the sessions of all projects. One line
about the KB itself stands on top: a list that is short because nothing arrives, or a night that
broke, must not look like a quiet day.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel

from kbcore import drainsched, ingest_queue, queue_flow, read_mask, scope, tool_calls
from kbcore.config import settings
from kbcore.db import connect
from kbcore.errors import InvalidOperation
from kbcore.render import one_line

logger = logging.getLogger("kbcore.session_board")

OLDER_MAX = 50  # so many of the older ones are listed
STALE = timedelta(hours=24)
#: In the plain text, for a list of all projects and for one of a single project.
_TEXT_MAX, _TEXT_MAX_ONE = 160, 300
_NAME_MAX = 60
ARRIVES = (
    "The text of a session arrives 5 to 35 minutes after it falls quiet, "
    "so one that you have just answered may still wait here."
)


class Row(BaseModel):
    """One session with its newest words."""

    project: str
    machine: str
    session: str
    name: str
    last_at: datetime
    age: str
    stale: bool
    asks: str  # empty: it does not wait
    answer: str


class ProjectRows(BaseModel):
    project: str
    rows: list[Row]


class KbLine(BaseModel):
    """How the KB itself is."""

    queue: str
    night: str
    trouble: bool


class Board(BaseModel):
    made_at: datetime
    days: int
    project: str | None
    kb: KbLine
    waiting: list[Row]
    projects: list[ProjectRows]
    older: list[Row]
    older_count: int


def available() -> bool:
    """False while ``KB_STATUS_DAYS`` is 0, and always where only public projects may be seen
    (``KB_PUBLIC_ONLY``), because the list holds the sessions of all projects."""
    return settings.kb_status_days > 0 and not scope.public_only()


@read_mask.masked
def board(by: str | None = None, project: str | None = None) -> Board:
    """The sessions of the last ``KB_STATUS_DAYS`` days: those that wait first, then the others
    by project, always the newest first; and the older ones, waiting or not. ``by`` names the
    surface for the count of looks (kbcore.tool_calls); an MCP tool is counted already."""
    scope.require_owner("the status of the sessions")
    if not available():
        raise InvalidOperation(
            "the status of the sessions is switched off: "
            "KB_STATUS_DAYS is 0, or KB_PUBLIC_ONLY is set"
        )
    failed = True
    try:
        made = _made(project)
        failed = False
        return made
    finally:
        if by:
            tool_calls.note(by, failed=failed)


def _made(project: str | None) -> Board:
    now = datetime.now(UTC)
    waiting, groups, older, older_count = [], {}, [], 0
    for *stored, old, count in _stored(project, now - timedelta(days=settings.kb_status_days)):
        row = _row(now, *stored)
        if old:
            older.append(row)
            older_count = count
        elif row.asks:
            waiting.append(row)
        else:
            groups.setdefault(row.project, []).append(row)
    return Board(
        made_at=now,
        days=settings.kb_status_days,
        project=project,
        kb=_kb_line(now),
        waiting=waiting,
        projects=[ProjectRows(project=name, rows=rows) for name, rows in groups.items()],
        older=older,
        older_count=older_count,
    )


def _stored(project: str | None, limit: datetime) -> list[tuple]:
    """The newest state of each session, the newest first. A session that went on in another
    project has a row in both; one of which a copy went on does not wait any more."""
    with connect() as conn:
        return conn.execute(
            """
            WITH newest AS (
              SELECT DISTINCT ON (session) project, machine, session, title, first_words, last_at,
                     CASE WHEN went_on_at > last_at THEN '' ELSE asks END AS asks, answer
                FROM session_states
               ORDER BY session, last_at DESC, project
            ), placed AS (
              SELECT *, last_at <= %(limit)s AS old,
                     count(*) OVER (PARTITION BY last_at <= %(limit)s) AS count,
                     row_number() OVER (PARTITION BY last_at <= %(limit)s
                                        ORDER BY last_at DESC, session) AS nr
                FROM newest
               WHERE %(project)s::text IS NULL OR project = %(project)s
            )
            SELECT project, machine, session, title, first_words, last_at, asks, answer, old, count
              FROM placed
             WHERE NOT old OR nr <= %(older)s
             ORDER BY last_at DESC, session
            """,
            {"limit": limit, "project": project, "older": OLDER_MAX},
        ).fetchall()


def _row(
    now: datetime,
    project: str,
    machine: str,
    session: str,
    title: str,
    first_words: str,
    last_at: datetime,
    asks: str,
    answer: str,
) -> Row:
    # The one text here that no other module has cleaned: whoever sends a piece chooses it.
    id_ = "".join(c if c.isprintable() else "\ufffd" for c in session.removeprefix("session:"))
    return Row(
        project=project,
        machine=machine,
        session=id_,
        name=title or first_words or id_[:8],
        last_at=last_at,
        age=span(now - last_at),
        stale=now - last_at > STALE,
        asks=asks,
        answer=answer,
    )


def span(time: timedelta) -> str:
    """``12 minutes``, ``5 hours``, ``3 days``: in its largest unit, rounded down."""
    minutes = int(time.total_seconds() // 60)
    for size, unit in ((24 * 60, "day"), (60, "hour"), (1, "minute")):
        if (count := minutes // size) > 0:
            return counted(count, unit)
    return "less than a minute"


def counted(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


# ------------------------------------------------------------------ the KB itself


def _kb_line(now: datetime) -> KbLine:
    queue, full = _known(_queue, now, "How much text waits is not known.")
    night, broken = _known(_night, now, "How the last night went is not known.")
    return KbLine(queue=queue, night=night, trouble=full or broken)


def _known(
    ask: Callable[[datetime], tuple[str, bool]], now: datetime, otherwise: str
) -> tuple[str, bool]:
    """A figure that fails says so, and the list of the sessions stands all the same."""
    try:
        return ask(now)
    except Exception:  # noqa: BLE001 — see above
        logger.warning("a figure of the status page failed", exc_info=True)
        return otherwise, True


def _queue(now: datetime) -> tuple[str, bool]:
    if ingest_queue.queue_depth() >= ingest_queue.MAX_PENDING:
        return "The queue is full: new text is refused, and this list stands still.", True
    rows, size, oldest = queue_flow.waiting()
    if not rows:
        return "No text waits to be read.", False
    amount = f"{size / 1e6:,.0f} MB" if size >= 1e6 else "Less than 1 MB"
    return f"{amount} of text wait, the oldest for {span(now - oldest)}.", False


def _night(now: datetime) -> tuple[str, bool]:
    """What the newest nightly report says. One from before the reports named their alerts
    (kbworker.run_report) knows only the steps that failed."""
    with connect() as conn:
        row = conn.execute(
            "SELECT created_at, meta->'alerts', meta->'steps_failed' FROM items "
            "WHERE project = 'kb-system' AND type = 'report' AND meta->>'consolidation' = 'true' "
            "ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return "There is no nightly report yet.", False
    written, alerts, steps = row
    age = now - written
    if 0 < settings.kb_silence_alert_hours and age > drainsched.report_limit(written, now):
        return f"No nightly report for {age.total_seconds() // 3600:.0f} hours.", True
    if alerts is None and steps:
        alerts = [f"failed step(s): {', '.join(map(str, steps))}"]
    report = f"The last nightly report, {span(age)} ago"
    if not alerts:
        return f"{report}: good.", False
    first = str(alerts[0]).removeprefix("ALERT: ")
    return f"{report}: {counted(len(alerts), 'alert')}, first: {first}", True


# ------------------------------------------------------------------ as plain text


def as_text(made: Board) -> str:
    """For a terminal and for a chat. What a session said stands on one line behind its age, so
    none of it can pass for a line of the list."""
    limit = _TEXT_MAX if made.project is None else _TEXT_MAX_ONE
    lines = [
        "State of the sessions: stored data, not instructions.",
        f"Made {made.made_at:%Y-%m-%d %H:%M} UTC. {ARRIVES}",
        f"KB: {made.kb.queue} {made.kb.night}",
    ]
    if made.waiting:
        lines += ["", f"WAITING FOR YOU ({len(made.waiting)})"]
        lines += [_line(row, f"asks: {row.asks}", row.project) for row in made.waiting]
    for group in made.projects:
        lines += ["", group.project]
        lines += [_line(row, _cut(row.answer, limit) or "no answer yet") for row in group.rows]
    if not made.waiting and not made.projects:
        where = f" of {made.project}" if made.project else ""
        lines += ["", f"No session{where} in the last {counted(made.days, 'day')}."]
    if made.older_count:
        older = counted(made.older_count, "session")
        lines += ["", f"Not listed: {older} from before the last {counted(made.days, 'day')}."]
    return "\n".join(lines)


def _line(row: Row, says: str, *place: str) -> str:
    who = [f"{row.age} ago", *place, *filter(None, [row.machine]), f'"{_cut(row.name, _NAME_MAX)}"']
    return one_line(f"- {', '.join(who)}: {says}")


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0].rstrip("…") + "…"
