"""kbcore.recall — what the session hooks put into a Claude session (PLAN.md §7.2).

The hooks ask at every prompt and at the start of a session, and print the answer as it is. The
KB writes all of it, so the choice of notes and the wording can change without an update on any
machine.

* ONLY WHAT IS PRINTED COUNTS AS READ. A row in access_log keeps a note from expiring and speaks
  for confirming it, so a note that is left out gets none. Nor does an answer that comes when the
  hook has given up (:data:`PATIENCE`): the session sees those notes another time.
* A SESSION IS SHOWN A NOTE ONCE, because from then on it has it in its context. After a
  compaction it has not, and the hook says so (``reset``). Only this process remembers what was
  shown: after a restart of the server a note may come a second time.
* An embedder that is away, a search that finds nothing and a caller without a mailbox are
  ordinary answers, never an error.
* WHAT SOMEBODY WROTE IS SEARCHED FOR (``KB_PROGRAM_TEXT``, off by default): the sentences that
  Claude Code puts around a prompt are not (:mod:`kbcore.program_text`), and a prompt that names
  no topic (:mod:`kbcore.recall_topic`) brings no notes, only the word about unread mail. A note
  about those sentences, or about the address of a session, makes room unless it is confirmed
  or an answer of the owner.
* WHAT WAS OF USE ON ONE DAY MAKES ROOM TOO (``KB_LASTING_SHARE``, off by default), at a prompt
  only: the machine notes that most likely tell the state of a past day (:mod:`kbcore.lasting`).
  Two lines may stay. Tested with real prompts, this rule took away many misleading
  lines and few helpful ones; without the two lines more of the help went.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import psycopg

from kbcore import (
    lasting,
    mail,
    program_text,
    recall_text,
    recall_topic,
    rerank,
    save_request,
    scope,
    search_text_only,
)
from kbcore.config import settings
from kbcore.db import connect, fail_fast
from kbcore.errors import DatabaseUnavailable, InvalidOperation
from kbcore.models import SearchHit
from kbcore.read_mask import masked
from kbcore.search import search

TOOL = "rest.recall"  # in access_log and search_misses
#: So much of a prompt is searched for.
QUERY_CHARS = 240
#: How many notes one event may bring.
PLACES = {"prompt": 3, "start": 5}
#: So many hits are looked at when some make room for what they are: with a floor, with
#: ``KB_PROGRAM_TEXT``, or at a prompt with ``KB_LASTING_SHARE``. Without scores a note that was
#: shown before leaves its place empty: the next hits are weaker, and nothing says whether they
#: answer the prompt at all.
LOOK_AT = 8
#: So many lines stay at a prompt, also of notes that were of use on one day only.
STAY = 2
#: So many seconds the hook waits for an answer (ST in kb-session-brief.sh).
PATIENCE = {"prompt": 26, "start": 20}
MAX_SESSIONS = 2_000
REMEMBER_SECONDS = 24 * 3600


@dataclass(frozen=True)
class Recalled:
    text: str = ""  # ready to print; empty if there is nothing to say
    ids: list[int] = field(default_factory=list)
    #: Hits that this session was shown before, that are not relevant enough, that are only about
    #: the program's own words, or that most likely were of use on one day only.
    left_out: int = 0


class _Shown:
    """The notes that each session was shown, by caller and session."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids: OrderedDict[tuple[str, str], tuple[float, frozenset[int]]] = OrderedDict()

    def to(self, who: tuple[str, str]) -> frozenset[int]:
        with self._lock:
            return self._fresh(who)

    def add(self, who: tuple[str, str], ids: Iterable[int]) -> None:
        with self._lock:
            self._ids[who] = (time.monotonic(), self._fresh(who).union(ids))
            self._ids.move_to_end(who)
            while len(self._ids) > MAX_SESSIONS:
                self._ids.popitem(last=False)

    def forget(self, who: tuple[str, str]) -> None:
        with self._lock:
            self._ids.pop(who, None)

    def _fresh(self, who: tuple[str, str]) -> frozenset[int]:
        at, ids = self._ids.get(who, (0.0, frozenset()))
        return ids if time.monotonic() - at < REMEMBER_SECONDS else frozenset()


_shown = _Shown()


def recall(
    event: str, text: str = "", project: str = "", session: str = "", mailbox: str = ""
) -> Recalled:
    """The text for one ``event`` of a session: ``prompt`` (``text`` is the prompt), ``start``
    (``text`` says what was done here lately) or ``reset`` (its context was compacted, which
    :mod:`kbcore.save_request` wants to know).

    ``project`` is the session's own; it is preferred, and hides no other. Without a ``session``
    nothing is remembered. ``mailbox`` is the name that the session uses for mail, ``-`` for the
    address without a name; if it is empty, nothing is said about mail.
    """
    began = time.monotonic()
    who = (scope.current().name, session)
    if event != "prompt":
        _shown.forget(who)
    if event == "reset":
        if session:
            save_request.compacted(project, session)
        return Recalled()
    if event not in PLACES or not text.strip():
        raise InvalidOperation("recall needs an event (prompt, start or reset) and a text")

    query = _query(event, text)
    deadline = began + PATIENCE[event] - 1  # a second for the way there and back
    places, floor = PLACES[event], settings.kb_recall_min_relevance
    sift = event == "prompt" and settings.kb_lasting_share > 0
    seen = _shown.to(who) if session else frozenset()
    found: list[str] = []
    echoes: set[int] = set()
    left_out = 0

    def pick(hits: list[SearchHit]) -> list[SearchHit]:
        nonlocal left_out
        if time.monotonic() >= deadline:
            return []
        relevance = rerank.last_scores()
        judged = floor > 0 and bool(relevance)
        skip = seen.union(i for i, score in relevance.items() if score < floor)
        bodies = _short_bodies(hits) if settings.kb_program_text else {}
        fit = _on_a_subject(hits, bodies)
        if sift:
            fit = _lasting(fit, skip if judged else frozenset())
        near = fit if judged else fit[:places]
        new = [h for h in near if h.item_id not in skip]
        echoes.update(_echoes(new, places))
        new = [h for h in new if h.item_id not in echoes]
        best = new[:places]
        lines = recall_text.lines(best, bodies if settings.kb_program_text else _short_bodies(best))
        if time.monotonic() >= deadline:
            return []
        left_out = len(hits) - len(fit) + len(near) - len(new)
        found.extend(lines)
        return best[: len(found)]

    parts = []
    # At the start the hook prints the whole mail note (kbrest.mail_note).
    if event == "prompt" and mailbox and (waiting := _mail_line(project, mailbox)):
        parts.append(waiting)
    hits = _search(
        query,
        boost_project=project or None,
        k=LOOK_AT if floor > 0 or settings.kb_program_text or sift else places,
        tool=TOOL,
        summaries=False,
        pick=pick,
    )
    if session and hits:
        _shown.add(who, [*echoes, *(i for h in hits for i in (h.item_id, *h.collapsed))])
    if found:
        parts.append(recall_text.block(event, project, found, search_text_only.note(hits)))
    return Recalled("\n\n".join(parts), [h.item_id for h in hits], left_out)


def _query(event: str, text: str) -> str:
    """The first part of the text. Empty for a prompt in which nobody asks about anything."""
    typed = event == "prompt" and settings.kb_program_text
    query = " ".join((program_text.asked(text) if typed else text).split())[:QUERY_CHARS]
    return "" if typed and not recall_topic.has_topic(query) else query


def _search(query: str, **options: Any) -> list[SearchHit]:
    """What was not asked is not a search that found nothing: no row says so."""
    return search(query, **options) if query else []


def _on_a_subject(hits: list[SearchHit], bodies: dict[int, str]) -> list[SearchHit]:
    """Without the notes about the program's own sentences and about the address of a session.
    A confirmed note and an answer of the owner stay, whatever they are about."""
    if not settings.kb_program_text:
        return hits
    return [
        h
        for h in hits
        if h.said_by
        or h.trust == "verified"
        or program_text.about(h.title, bodies.get(h.item_id)) is None
    ]


def _lasting(hits: list[SearchHit], skip: frozenset[int]) -> list[SearchHit]:
    """Count only the other notes that can be shown. Cut the low ones in their original
    order so a line lost to the floor or shown before has no weaker replacement."""
    passing = lasting.passing([h.item_id for h in hits])
    good = [h for h in hits if h.item_id not in passing and h.item_id not in skip]
    low = [h for h in hits if h.item_id in passing]
    return good + low[: max(0, STAY - len(good))]


def _echoes(hits: list[SearchHit], places: int) -> set[int]:
    """What the night wrote from the same dialog as an answer of the owner that is shown too: it
    comes from the same session, and its quote lies in the quote of that answer. It says the same
    and would take another note's place. The quote alone names no dialog: "Answer: Keep both"
    stands in many. One that a person has confirmed stays."""
    said = [h.item_id for h in hits[:places] if h.said_by]
    if not said:
        return set()
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT i.id, coalesce(i.meta->>'quote', ''),
                   coalesce(btrim(q.meta->>'source_uri'), s.uri)  -- of an answer, of any other
              FROM items i LEFT JOIN sources s ON s.id = i.source_id
              LEFT JOIN ingest_queue q ON q.id = (i.meta->'dialog'->>'queue_id')::bigint
             WHERE i.id = ANY(%s)
            """,
            ([h.item_id for h in hits],),
        ).fetchall()
    quotes = {item_id: " ".join(quote.split()) for item_id, quote, _ in rows}
    session = {item_id: uri for item_id, _, uri in rows}
    others = [h.item_id for h in hits if not h.said_by and h.trust != "verified"]
    return {
        item_id
        for item_id in others
        if "Answer: " in (quote := quotes.get(item_id, ""))
        and any(session[item_id] == session.get(a) and quote in quotes.get(a, "") for a in said)
    }


@masked
def _short_bodies(hits: list[SearchHit]) -> dict[int, str]:
    """The whole text of the short ones among ``hits``, by id."""
    if not hits:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, body FROM items WHERE id = ANY(%s) AND length(body) <= %s",
            ([h.item_id for h in hits], recall_text.WHOLE_CHARS),
        ).fetchall()
    return dict(rows)


def _mail_line(project: str, mailbox: str) -> str:
    if settings.kb_mail_hourly_limit <= 0:  # sending is switched off on this server
        return ""
    try:
        with fail_fast():
            me, new, urgent = mail.unannounced(project or None, "" if mailbox == "-" else mailbox)
    except (InvalidOperation, DatabaseUnavailable, psycopg.Error):
        return ""
    return recall_text.mail_line(me, new, urgent) if new else ""
