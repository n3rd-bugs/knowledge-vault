"""kbcore.llm_silence — a model server that takes every request and answers none.

One request may take ten minutes. Without a limit across requests, a server that hangs is
given those ten minutes for every piece of every session and by every model: up to 15 hours
of a night. But a text can also be too long for a model, so a request that ran into the limit
does not say whose fault it was. After :data:`SILENT_MAX` of them in a row the model is asked
for a single word:

- It answers: the texts were too much for it, and the count starts again.
- It does not: for :data:`REST_SECONDS` every call fails at once, as an outage
  (:class:`~kbcore.errors.ExtractorUnavailable`), and the drain stops for the night
  (``kbworker.drainloop``). The next call after that asks for the word first.

The count is this process's own and starts new with every nightly pass.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from kbcore import llm_caps
from kbcore.config import settings
from kbcore.errors import ExtractorUnavailable

logger = logging.getLogger(__name__)

SILENT_MAX = 3
REST_SECONDS = 900.0
_WORD_TIMEOUT = httpx.Timeout(180.0, connect=10.0)  # several times the slowest model load

_unanswered = 0  # requests in a row that ran into the time limit
_silent_until = 0.0


def reset() -> None:
    """Forget what was seen: it answered, or a new pass begins."""
    global _unanswered, _silent_until
    _unanswered, _silent_until = 0, 0.0


def is_silent() -> bool:
    """Whether calls fail at once now."""
    return time.monotonic() < _silent_until


def guard(payload: dict[str, Any]) -> None:
    """Before a request: raise when nobody would answer it."""
    if _unanswered < SILENT_MAX:
        return
    if is_silent() or not _answers(payload):
        raise ExtractorUnavailable(
            f"{settings.ollama_url} left {_unanswered} requests in a row unanswered"
        )


def timed_out(payload: dict[str, Any]) -> None:
    """After a request that ran into the time limit."""
    global _unanswered
    _unanswered += 1
    if _unanswered >= SILENT_MAX and _answers(payload):
        logger.warning("%s answers: its last texts were too much for it", payload["model"])


def _answers(payload: dict[str, Any]) -> bool:
    """Ask the model for one word, in the same window: another one would load it anew."""
    global _silent_until
    word = {
        "model": payload["model"],
        "keep_alive": payload["keep_alive"],
        "stream": False,
        "options": {**llm_caps.options(), "num_predict": 1},
        "messages": [{"role": "user", "content": "Say yes."}],
    }
    try:
        httpx.post(f"{settings.ollama_url}/api/chat", json=word, timeout=_WORD_TIMEOUT)
    except httpx.TransportError as e:
        _silent_until = time.monotonic() + REST_SECONDS
        logger.error(
            "%s takes requests and answers none (%d in a row, then %s): not asked for %.0f min",
            settings.ollama_url,
            _unanswered,
            type(e).__name__,
            REST_SECONDS / 60,
        )
        return False
    reset()  # any reply will do, an error too: the texts of this run get their turn again
    return True
