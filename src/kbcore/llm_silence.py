"""kbcore.llm_silence — a model server that does not answer.

One request may take ten minutes. Without a limit across requests, a server that hangs is
given those ten minutes for every piece of every session and by every model: up to 15 hours
of a night. But a text can also be too long for a model, so a request that ran into the limit
does not say whose fault it was. After :data:`SILENT_MAX` of them in a row the model is asked
for a single word:

- It answers: the texts were too much for it, and the count starts again.
- It does not: for :data:`REST_SECONDS` every call fails at once, as an outage
  (:class:`~kbcore.errors.ExtractorUnavailable`), and the drain stops for the night
  (``kbworker.drainloop``). The next call after that asks for the word first.

Two kinds of trouble do not stop the drain while it reads the queue (:func:`reading`):

- Only an extra model does not answer. The primary one is asked for the word too, and if it
  answers, the extra one is left out until the reading ends.
- The server is away: it refuses a request, or goes away in the middle of one. The drain waits
  until it takes requests again, :data:`WAIT_SECONDS` in all, and sends that request again.

The count is this process's own and starts new with every nightly pass.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

from kbcore import llm_caps, llm_slot
from kbcore.config import settings
from kbcore.errors import ExtractorUnavailable

logger = logging.getLogger(__name__)

SILENT_MAX = 3
REST_SECONDS = 900.0
WAIT_SECONDS = 600.0
_POLL_SECONDS = 5.0
_WORD_TIMEOUT = httpx.Timeout(180.0, connect=10.0)  # several times the slowest model load
_AWAY = (httpx.NetworkError, httpx.ConnectTimeout, httpx.RemoteProtocolError)


@dataclass
class _Reading:
    stop: Callable[[], str | None]
    waited: float = 0.0
    left_out: list[str] = field(default_factory=list)


_reading: _Reading | None = None
_unanswered = 0  # requests in a row that got no answer
_silent_until = 0.0


def reset() -> None:
    """Forget what was seen: it answered, or a new pass begins."""
    global _unanswered, _silent_until
    _unanswered, _silent_until = 0, 0.0


def is_silent() -> bool:
    """Whether calls fail at once now."""
    return time.monotonic() < _silent_until


@contextmanager
def reading(stop: Callable[[], str | None]) -> Iterator[list[str]]:
    """While the drain reads the queue. Gives a list; a model that is left out is added to it.

    A request may wait in here, so none may be sent from inside a transaction. The wait ends
    when ``stop`` gives a reason to end the pass.
    """
    global _reading
    _reading = _Reading(stop)
    try:
        yield _reading.left_out
    finally:
        _reading = None


def guard(payload: dict[str, Any]) -> None:
    """Before a request: raise when nobody would answer it."""
    if _reading and payload["model"] in _reading.left_out:
        raise ExtractorUnavailable(f"{payload['model']} does not answer and is left out")
    if _unanswered < SILENT_MAX:
        return
    if is_silent() or not _answers(payload):
        raise ExtractorUnavailable(
            f"{settings.ollama_url} left {_unanswered} requests in a row unanswered"
        )


def send(payload: dict[str, Any], timeout: httpx.Timeout) -> httpx.Response:
    """Send one request, and again when the server was away and is back. While it waits, no other
    model keeps the card (:mod:`kbcore.llm_slot`): that would look like a server that hangs."""
    url = f"{settings.ollama_url}/api/chat"
    try:
        with llm_slot.insisting(payload["model"]):
            return httpx.post(url, json=payload, timeout=timeout)
    except _AWAY:
        if not _comes_back():
            raise
    with llm_slot.insisting(payload["model"]):
        return httpx.post(url, json=payload, timeout=timeout)


def unanswered(payload: dict[str, Any], error: httpx.TransportError) -> None:
    """After a request without an answer. It counts if it ran into the time limit, and while
    the drain reads also if the server went away under it a second time."""
    global _unanswered
    lost = _reading is not None and isinstance(error, _AWAY)
    if is_silent() or not (lost or isinstance(error, httpx.ReadTimeout)):
        return
    _unanswered += 1
    if _unanswered >= SILENT_MAX and _answers(payload):
        logger.warning("%s answers: its last texts were too much for it", payload["model"])


def _comes_back() -> bool:
    """Whether the server takes requests again. Only the reading of the queue waits for it."""
    if _reading is None:
        return False
    left = WAIT_SECONDS - _reading.waited
    logger.warning("%s is away: waiting for it, %.0f s at most", settings.ollama_url, left)
    while _reading.waited < WAIT_SECONDS and not _reading.stop():
        since = time.monotonic()
        time.sleep(_POLL_SECONDS)
        back = _takes_requests()
        _reading.waited += time.monotonic() - since
        if back:
            return True
    _rest(f"is still away after {_reading.waited:.0f} s of waiting")
    return False


def _takes_requests() -> bool:
    try:
        httpx.get(f"{settings.ollama_url}/api/version", timeout=_POLL_SECONDS)
    except httpx.TransportError:
        return False
    return True


def _answers(payload: dict[str, Any]) -> bool:
    """Ask the model for one word, in the same window: another one would load it anew."""
    model, primary = payload["model"], settings.kb_extract_model
    word = {
        "model": model,
        "keep_alive": payload["keep_alive"],
        "stream": False,
        "options": {**llm_caps.options(), "num_predict": 1},
        "messages": [{"role": "user", "content": "Say yes."}],
    }
    try:
        send(word, _WORD_TIMEOUT)
    except httpx.TransportError as e:
        if is_silent():
            return False  # it was away for too long
        if _reading is None or model == primary:
            why = f"{_unanswered} in a row, then {type(e).__name__}"
            _rest(f"takes requests and answers none ({why})")
        elif _answers({**payload, "model": primary}):
            _reading.left_out.append(model)
            logger.error("%s does not answer, %s does: the first is left out", model, primary)
        return False
    reset()  # any reply will do, an error too: the texts of this run get their turn again
    return True


def _rest(why: str) -> None:
    """Give the server up for a while."""
    global _unanswered, _silent_until
    _unanswered = max(_unanswered, SILENT_MAX)  # so that the word is asked for first after it
    _silent_until = time.monotonic() + REST_SECONDS
    logger.error("%s %s: not asked for %.0f min", settings.ollama_url, why, REST_SECONDS / 60)
