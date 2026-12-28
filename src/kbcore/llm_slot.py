"""kbcore.llm_slot — a request that waits for its model tells the one on the card to go.

The card holds one model. A request for another one makes Ollama mark the loaded one as "goes
when it is idle", and waits for that. But it marks it only once, and forgets the mark as soon as
one more request for the loaded model overlaps and names a time to stay (its issue 19182,
KB 54571). Then the one that waits, and everybody behind it, waits until that time is over: ten
minutes after the last use.

Twice in December 2026 the nightly pass stood still because of that, for 28 and for 52 minutes.
A request for a line on the phone (:mod:`kbcore.turn_note`) had come while the pass changed its
model. Its sender soon gave up, but it stood first in the queue, and later ones took the mark back.

Nobody is told to go BEFORE the request: only for one that is waiting already does Ollama look
whether the memory of the old model is free again. Without that look the new one may be loaded
with a part of it on the processor, and stays so as long as it is used.

It is for the requests to the Ollama of ``OLLAMA_URL``: the chats (:mod:`kbcore.llm_silence`) and
those embeddings that are not made on another machine (:mod:`kbcore.embed`).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from kbcore.config import settings

logger = logging.getLogger(__name__)

#: The slowest model is loaded in 25 seconds, and while one loads there is nobody to send away.
EVERY = 20.0
_PATIENCE = httpx.Timeout(10.0, connect=3.0)


@contextmanager
def insisting(model: str) -> Iterator[None]:
    """Around a request: while it waits, make room for ``model`` every :data:`EVERY` seconds."""
    done = threading.Event()

    def insist() -> None:
        while not done.wait(EVERY):
            make_room(model)

    threading.Thread(target=insist, name="kb-llm-room", daemon=True).start()
    try:
        yield
    finally:
        done.set()


def make_room(model: str) -> None:
    """Tell the models on the card to go, if ``model`` is not among them. One that is at work
    finishes its answer first. When this fails, the next time is soon enough."""
    url = settings.ollama_url
    try:
        reply = httpx.get(f"{url}/api/ps", timeout=_PATIENCE)
        loaded = [str(each["name"]) for each in reply.json()["models"]]
        if _full(model) in map(_full, loaded):
            return
        for other in loaded:
            logger.warning("%s waits for the card, so %s is told to go", model, other)
            body = {"model": other, "keep_alive": 0}
            httpx.post(f"{url}/api/generate", json=body, timeout=_PATIENCE)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as e:
        logger.info("no room was made for %s: %s", model, type(e).__name__)


def _full(name: str) -> str:
    """``bge-m3`` and ``bge-m3:latest`` are the same model."""
    return name if ":" in name else f"{name}:latest"
