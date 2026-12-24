"""kbworker.answers — the answers in question dialogs become notes, without a model.

A dialog of Claude Code holds the question, the options with their meaning and the answer word
for word. This module says what each answer is, who gave it and whether it is worth a note.
Every ten minutes kb-worker makes notes of what came in from the machines in
``KB_ANSWER_MACHINES``, where only the owner answers.

``$KB_STATE_DIR/answers.json`` holds the last queue number that was read, and the machines that
were named then. Without it, and when another machine is named, the last 14 days are read again:
every answer has an address of its own, so no note is made twice.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kbcore import answers, embed
from kbcore.answers import Answer, Row
from kbcore.config import settings
from kbcore.errors import DatabaseUnavailable, EmbedderUnavailable
from kbcore.scrub import scrub
from kbcore.session_records import PERSON, Answered, answered, asks_secret, records, speaker
from kbcore.unicode_safe import clean

logger = logging.getLogger("kbworker.watcher")

CHECK_INTERVAL = 600.0  # seconds between two readings of the queue
MARKER = "answers.json"
FIRST_DAYS = 14  # how far back an answer can become a note
STEP = 500  # queue numbers read at once
#: Every run starts this many numbers before the last one: a row can appear after a row with a
#: higher number, when the transaction that brought it took longer.
OVERLAP = 50
#: Seconds after which a run stops at the next new note. The first one can find hundreds of answers,
#: and while a nightly pass has the model server, each of them waits most of a minute for it.
SLICE = 20.0
TITLE_CHARS = 160

#: Why an answer gives no note.
SECRET = "it may hold a secret"
GO_AHEAD = "it only says yes or go on"
TOO_SHORT = "it is too short"
NOBODY = "its record does not say that a person gave it"
NO_ID = "its record has no id"

#: An answer of nothing but these words says that the work goes on, not what was decided.
_GO_AHEAD = frozenset(
    "yes yep yeah sure ok okay fine good right correct agreed please thanks "
    "continue proceed go ahead on do it that now".split()
)
#: Beside what :func:`asks_secret` knows. Whoever types an answer to such a question may type a
#: PIN or a login, which nothing but the question tells from other words.
_LOGIN = (
    r"tokens?|(?:pass)?keys?|cred(?:ential)?s?|(?:log|sign)[ -]?(?:ins?|into)|log[ -]?on|pins?"
    r"|pwd?|passwd|passwort|kennwort|zugangsdaten|psk|otp|2fa"
    r"|(?:one-?time|verification|security|access) codes?"
)
_MAY_ASK_SECRET = re.compile(rf"\b(?:{_LOGIN})\b", re.IGNORECASE)
#: The same in somebody's own words. There such a word is as often what the answer is about ("only
#: sessions with a token"), so the words around it must look as if a value came.
_MAY_TELL_SECRET = re.compile(
    rf"\b(?:{_LOGIN}) (?:(?:for|of) \S+ )?(?:is|are|ist|lautet)\b|\b(?:{_LOGIN}) ?[:=]"
    r"|\b(?:pwd?|passwort|kennwort|zugangsdaten)\b|\b(?:pins?|codes?) \S*\d"
    r"|\b(?:log|sign)[ -]?(?:in|into|on)\b.* with\b",
    re.IGNORECASE,
)
#: What an id of a record looks like. Another one may not fit into an index of the database.
_ID = re.compile(r"[\w-]{1,200}", re.ASCII)
_MASTER = "owner"  # the name of the master token; it belongs to no machine


def collect() -> int:
    """Make notes of the answers that came in since the last run; returns how many. Never raises:
    when the embedder or the database is away, or the time is up, the next run goes on at the same
    place."""
    if not settings.answer_machines:
        return 0
    made, began = 0, time.monotonic()
    try:
        last = _last_read()
        for upto, some in in_steps(_behind(last)):
            time_is_up = False
            for answer in some:
                made += _stored(answer)
                if time_is_up := made > 0 and time.monotonic() - began > SLICE:
                    break
            if time_is_up:  # the marker stays: the next run finds these notes and goes on behind
                break
            if upto != last:
                _remember(upto)
    except Exception:  # noqa: BLE001 — the loop of the worker goes on whatever happens here
        logger.warning("answers in dialogs: stopped, the next run goes on here", exc_info=True)
    if made:
        logger.info("%s answers in dialogs became notes", made)
    return made


def _stored(answer: Answer) -> bool:
    """Whether a note was made. An answer that cannot be stored costs one warning."""
    if answer.no_note or machine(answer.sent_by) not in settings.answer_machines:
        return False
    for again in (True, False):
        try:
            return answers.store(answer) is not None
        except DatabaseUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 — one text must not stop the others
            if isinstance(e, EmbedderUnavailable):
                embed.embed_one("Is anybody there?")  # raises when not: then all answers wait
                if again:
                    continue  # it was away for a moment
            logger.warning("no note of the answer %s", answer.uri, exc_info=True)
            break
    return False


def _path() -> Path:
    return Path(settings.kb_state_dir).expanduser() / MARKER


def _last_read() -> int:
    """The last queue number that was read; 0 if it is not known, or if a machine is named now
    whose answers were passed over then."""
    try:
        marker = json.loads(_path().read_text(encoding="utf-8"))
        last, machines = int(marker["queue_id"]), set(marker["machines"])
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("%s is unreadable; %s days of answers are read again", _path(), FIRST_DAYS)
        return 0
    return last if machines.issuperset(settings.answer_machines) else 0


def _behind(last: int) -> int:
    """The queue number behind which this run reads."""
    oldest = answers.first_id(FIRST_DAYS) - 1
    if last > answers.newest_id():  # the database came back from an older copy
        return oldest
    return max(oldest, last - OVERLAP)


def _remember(queue_id: int) -> None:
    path = _path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        marker = {
            "queue_id": queue_id,
            "machines": settings.answer_machines,
            "at": datetime.now(UTC).isoformat(),
        }
        tmp.write_text(json.dumps(marker), encoding="utf-8")
        tmp.replace(path)  # atomic on POSIX, like the other markers
    except OSError:
        logger.warning("%s is not writable; the next run reads the same rows again", path)


def machine(sent_by: str) -> str:
    """The machine that a token's name proves: the part behind the @ of ``project@machine``, in
    small letters. ``owner`` is the master token. Any other name proves none."""
    _project, at, name = sent_by.strip().lower().rpartition("@")
    if not at:
        return name if name == _MASTER else ""
    return "" if name == _MASTER else name


def found(rows: Iterable[Row]) -> Iterator[Answer]:
    """The answers in these lines. A line that cannot be read costs one warning."""
    for row in rows:
        try:
            read = [a for record in records(row.line.encode()) for a in _answers(row, record)]
        except Exception:  # noqa: BLE001 — one odd record must not cost the others
            logger.warning("an answer in queue row %s cannot be read", row.queue_id, exc_info=True)
            continue
        yield from read


def arrived(days: int) -> Iterator[Answer]:
    """What was answered in the sessions that arrived in the last ``days`` days, each answer once:
    a resumed or forked session sends its dialogs again."""
    seen: set[str] = set()
    for _upto, some in in_steps(answers.first_id(days) - 1):
        for answer in some:
            if answer.uri not in seen:
                yield answer
            if answer.uri:
                seen.add(answer.uri)


def in_steps(after: int) -> Iterator[tuple[int, Iterator[Answer]]]:
    """The answers behind queue number ``after``, with the number up to which each step reads."""
    newest = answers.newest_id()
    while after < newest:
        upto = min(after + STEP, newest)
        yield upto, found(answers.queued(after, upto))
        after = upto


def _answers(row: Row, record: dict[str, Any]) -> Iterator[Answer]:
    call, given_at = _call(record), _given_at(record, row.arrived_at)
    by_a_person = _by_a_person(record)
    for a in answered(record.get("toolUseResult")):
        quote, no_note = _judged(a)
        if not by_a_person:
            no_note = NOBODY
        uri = f"dialog:{call}#{a.place}" if call else ""
        no_note = no_note or ("" if uri else NO_ID)
        note = {} if no_note else _note(a)
        yield Answer(
            queue_id=row.queue_id,
            project=row.project,
            sent_by=row.sent_by,
            given_at=given_at,
            uri=uri,
            quote=quote,
            no_note=no_note,
            **note,
        )


def _call(record: dict[str, Any]) -> str:
    """The id of the tool call that the dialog answers. The copies in resumed and forked
    sessions keep it; the ``uuid`` of the record, the second choice, is new in each."""
    message = record.get("message")
    blocks = message.get("content") if isinstance(message, dict) else None
    calls = [b.get("tool_use_id") for b in blocks if isinstance(b, dict)] if blocks else []
    for value in (*calls, record.get("uuid")):
        if isinstance(value, str) and _ID.fullmatch(value):
            return value
    return ""


def _given_at(record: dict[str, Any], arrived_at: datetime) -> datetime:
    """When it was answered, by the clock of that machine; never later than it arrived."""
    try:
        at = datetime.fromisoformat(str(record.get("timestamp")))
    except ValueError:
        at = arrived_at
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return min(at, arrived_at).astimezone(UTC)


def _by_a_person(record: dict[str, Any]) -> bool:
    """Claude Code notes who allowed the call of a tool, and in a dialog that is who answered:
    ``user_temporary`` for a person, another word for a hook or a rule of the settings
    (``userSettings``). Where no such word stands, nobody knows who it was."""
    allowed = record.get("permissionDecision")
    source = allowed.get("source") if isinstance(allowed, dict) else None
    return isinstance(source, str) and source.startswith("user_") and speaker(record) == PERSON


def _judged(a: Answered) -> tuple[str, str]:
    """The passage as it may be shown, and why it is not worth a note (empty if it is)."""
    if (a.typed or a.note) and _about_a_secret(a):
        return scrub(clean(f"Question: {a.question}\nAnswer: [REDACTED:answer]"))[0], SECRET
    quote = scrub(clean(a.text))[0]
    if "[REDACTED:" in quote:
        return quote, SECRET
    if a.meanings or a.note:
        return quote, ""  # also a "Yes": the description says what was decided
    if _GO_AHEAD.issuperset(re.findall(r"\w+", a.answer.lower())):
        return quote, GO_AHEAD
    return quote, TOO_SHORT if sum(map(str.isalnum, a.answer)) < 3 else ""


def _about_a_secret(a: Answered) -> bool:
    """Whether the words that somebody typed may be a credential. The scrubber knows one by its
    form or by the word right before it, and here that word may stand in the question."""
    own = _one_line(f"{a.answer} {a.note}")
    return (
        _MAY_ASK_SECRET.search(a.question) is not None
        or _MAY_TELL_SECRET.search(own) is not None
        or asks_secret(f"{a.question}\n{own}")
    )


def _note(a: Answered) -> dict[str, str]:
    """The title is the question. One that is too long for it stands whole in the body too, behind
    the answer: a search result and a recalled line show only the beginning of a long body."""
    question, said = clean(a.question), clean(a.text[len(f"Question: {a.question}\n") :])
    line = _one_line(question)
    asked = [line.lower(), *sorted(_one_line(label).lower() for label in a.labels)]
    return {
        "title": _cut(line),
        "body": said if len(line) <= TITLE_CHARS else f"{said}\n\nQuestion: {question}",
        "key": hashlib.sha256(clean("\n".join(asked)).encode()).hexdigest(),
    }


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _cut(line: str) -> str:
    """``line`` within TITLE_CHARS, cut at a word."""
    if len(line) <= TITLE_CHARS:
        return line
    head = line[:TITLE_CHARS].rpartition(" ")[0]
    if len(head) < TITLE_CHARS // 2:  # one very long word, or a script without spaces
        head = line[: TITLE_CHARS - 1]
    return head + "\N{HORIZONTAL ELLIPSIS}"
