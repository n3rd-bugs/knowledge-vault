"""kbcore.embed — Ollama /api/embed batch embeddings (PLAN.md §5.1, OPS-1).

GPU is a guest: every call sets a short keep_alive so the model unloads quickly
after use (Invariant 8). ``KB_EMBED_DEVICE=cpu`` forces CPU as an escape hatch.

E2 eval identity (review #10): :func:`configured_hosts` is the ONE preference
list both the call path and the eval epoch key (``kbcore.eval_epoch``) read;
which of those hosts actually SERVED a query embed is recorded per thread
(:func:`last_query_host` -> ``eval_embed_host``), and :func:`query_fingerprint`
hashes a fixed probe's query vector (``eval_embed_fingerprint``) — so a night
measured on the fallback host or a changed embedder is visible in meta. The
probe's own host and that host's server/model identity are read by
:mod:`kbcore.embed_identity` (``eval_embed_fingerprint_host`` /
``eval_embed_runtime``).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from contextlib import nullcontext
from urllib.parse import urlsplit, urlunsplit

import httpx

from kbcore import llm_meter, llm_slot
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable, ExtractionFailed
from kbcore.unicode_safe import clean_obj

# Short keep-alive per OPS-1 — embedder loads on demand and unloads fast.
logger = logging.getLogger("kbcore.embed")

KEEP_ALIVE = "2m"
# The DRAIN budget, as in llm.py. Ollama's own model-load budget is 300s: with less, the
# client gives up on a model that is about to be ready, and the drain books a failure.
_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
# Circuit breaker: seconds a host stays "down" after failing, before one call may probe it
# again. Short enough to pick up a returning gaming box within a minute or two, long
# enough that a drain does not pay the connect timeout on every call.
_HOST_DOWN_SECONDS = 90.0
_down_until: dict[str, float] = {}
# Queries come minutes apart, so 90 s would let nearly each one dial a dead host again.
# Their marks are their own: a drain never loses a host to a query's short connect limit.
_QUERY_HOST_DOWN_SECONDS = 900.0
_query_down_until: dict[str, float] = {}


def _is_down(host: str, *, query: bool = False) -> bool:
    """True while ``host`` is inside its cooldown; a query also heeds the drain's marks."""
    until = _down_until.get(host, 0.0)
    if query:
        until = max(until, _query_down_until.get(host, 0.0))
    return time.monotonic() < until


def _leave_out(host: str, *, last: bool, query: bool) -> bool:
    """Whether this call passes ``host`` by. The LAST host is the fallback of last resort,
    and a wrong verdict there would fail the call outright: only a query, which its caller
    can answer without a vector, leaves it out, and only after a query failed on it."""
    if last:
        return query and time.monotonic() < _query_down_until.get(host, 0.0)
    return _is_down(host, query=query)


def _mark_down(host: str, *, query: bool = False, long: bool = False) -> None:
    """Open the breaker for ``host`` — logged once per trip, not per call."""
    seconds = _QUERY_HOST_DOWN_SECONDS if query and long else _HOST_DOWN_SECONDS
    if not _is_down(host, query=query):
        who = " for queries" if query else ""
        logger.warning("embed host %s marked down%s for %.0fs", host, who, seconds)
    (_query_down_until if query else _down_until)[host] = time.monotonic() + seconds


def _mark_up(host: str) -> None:
    """Close both breakers after a success: whoever got through, the host is back."""
    marks = [m.pop(host, None) for m in (_down_until, _query_down_until)]
    if any(m is not None for m in marks):
        logger.info("embed host %s is back", host)


def reset_host_health() -> None:
    """Forget all breaker state — for tests and for an explicit operator retry."""
    _down_until.clear()
    _query_down_until.clear()


# Serving-host telemetry (E2): thread-local like kbcore.rerank's participation
# marker — the eval replays its golden searches synchronously on one thread.
_served = threading.local()
# FIXED probe for query_fingerprint. Changing it re-keys every fingerprint series.
FINGERPRINT_PROBE = "knowledge vault embed fingerprint probe: hybrid search over engineering notes"


def configured_hosts() -> list[str]:
    """The embed hosts in PREFERENCE order: ``KB_EMBED_URL``'s, then the main Ollama.

    Configuration only — the breaker's runtime "down" verdicts are applied on
    top by :func:`embed_texts`, so a serving fallback never changes this list
    (nor, therefore, the eval epoch key built from it).
    """
    hosts = [settings.embed_url]
    if settings.embed_url != settings.ollama_url.rstrip("/"):
        hosts.append(settings.ollama_url.rstrip("/"))
    return hosts


def public_host(url: str) -> str:
    """``url`` without userinfo, query or fragment — safe for report meta and logs."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def last_query_host() -> str | None:
    """The configured host (credential-free) that served this thread's last SUCCESSFUL
    query embedding; None before any, or when a test double served it."""
    return getattr(_served, "query", None)


def query_fingerprint() -> str:
    """12-hex sha256 of :data:`FINGERPRINT_PROBE`'s QUERY embedding rounded to 4 decimals.

    One embed call (through :func:`embed_query`, so the query prefix is part of
    the identity). ``+ 0.0`` folds -0.0 into 0.0 so a sign flip of a component
    that rounds to zero cannot change the hash.

    An EXACT-equality flag over the 4-decimal probe vector, nothing softer: a
    host that is not load-deterministic (EPOCHS.md: the preferred host measured
    cosine 0.999837 between two loads) yields a NEW value after every model
    load, so a CHANGE is only meaningful read together with
    ``eval_embed_runtime`` and ``eval_embed_fingerprint_host`` (which host,
    which server build, which model digest served the probe); NO change proves
    bit-level identity of the 4-decimal vector.
    """
    vec = embed_query(FINGERPRINT_PROBE, patient=True)
    canon = ",".join(f"{round(x, 4) + 0.0:.4f}" for x in vec)
    return hashlib.sha256(canon.encode("ascii")).hexdigest()[:12]


# The INTERACTIVE budget. A user's kb_search must never inherit the drain's patience.
# embed_query is the seam between the two and the only user of this object, so passing
# it also tells embed_texts that somebody waits for the answer. A live host on the LAN
# connects in milliseconds; a cold model load takes about 9 s. A host that has another one
# behind it gets 11 s, so that the other one can still be asked.
_QUERY_TIMEOUT = httpx.Timeout(15.0, connect=1.5)
_QUERY_FIRST_READ = 11.0
# All hosts of one query together: the hook's search at session start gives up after 20 s.
_QUERY_TOTAL_SECONDS = 18.0
# The nightly measurements embed queries too, but nobody waits for them and one failure
# costs the night: more time per host, no common total, and the marks of the drain.
_PATIENT_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def _query_timeout(started: float, *, last: bool) -> httpx.Timeout:
    """The next host's limits, cut to what earlier hosts left of the total."""
    connect = _QUERY_TIMEOUT.connect
    left = _QUERY_TOTAL_SECONDS - (time.monotonic() - started) - connect
    read = _QUERY_TIMEOUT.read if last else _QUERY_FIRST_READ
    return httpx.Timeout(max(1.0, min(read, left)), connect=connect)


def _classify_embed_error(e: httpx.HTTPError, host: str | None = None) -> Exception:
    """Connectivity (defer) vs content (bounded) for an embed HTTP failure.

    A 4xx shaped by a pathological chunk is deterministic → :class:`ExtractionFailed`
    (the queue drain bounds it via the attempts cap). Everything else — connect
    errors, timeouts, model-not-loaded, 5xx — is transient →
    :class:`EmbedderUnavailable`, deferred and retried, with the deferral cap as
    the escape hatch for a "transient" that never heals.
    """
    # Name the host that ACTUALLY failed: with the remote's address on it, a failure of
    # the fallback looks like a network problem.
    msg = f"embedding call to {host or settings.embed_url} failed: {e.__class__.__name__}: {e}"
    if isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code
        body = (e.response.text or "").lower()
        model_missing = status == 404 or ("model" in body and "not found" in body)
        if not model_missing and 400 <= status < 500:
            return ExtractionFailed(msg)
        return EmbedderUnavailable(msg)
    # A ReadTimeout is transient, not ExtractionFailed: ONE pathological chunk may cause
    # it, but so does a starved embedder (28 rows of one drain, while VRAM was full). The
    # deferral counter tells them apart: a stall heals and the row drains later, a bad
    # chunk keeps timing out until mark_deferred fails it at DEFERRAL_CAP. Deferring
    # costs a retry; misclassifying costs the row.
    return EmbedderUnavailable(msg)


def embed_texts(texts: list[str], *, timeout: httpx.Timeout | None = None) -> list[list[float]]:
    """Embed a batch of texts. Returns one ``KB_EMBED_DIM`` vector per text.

    ``timeout`` defaults to the drain budget; the read path passes
    :data:`_QUERY_TIMEOUT`, and with it gets the limits and the breaker of a query.
    """
    if not texts:
        return []
    # httpx's json= encodes STRICT UTF-8, so one lone surrogate in the batch raised
    # UnicodeEncodeError before the request left (incident 2026-10-18, kbcore.unicode_safe).
    # The boundaries upstream already clean, so a hit here names a NEW leak.
    safe = clean_obj(texts)
    if safe is not texts:
        logger.warning("embed input carried lone surrogate(s); replaced with U+FFFD")
    payload: dict = {
        "model": settings.kb_embed_model,
        "input": safe,
        "keep_alive": KEEP_ALIVE,
    }
    if settings.kb_embed_device == "cpu":
        payload["options"] = {"num_gpu": 0}
    # The embed host may be a SECOND machine (KB_EMBED_URL) that is not always
    # ours: a PREFERENCE, never a dependency. If it cannot be reached we fall back
    # to the main host, slower under VRAM contention but always there.
    hosts = configured_hosts()
    preferred = hosts[0] if hosts else None  # the meter tells it from a fallback
    # Skip a host known to be down: a drain once spent 12 minutes on connect timeouts alone.
    query = timeout is _QUERY_TIMEOUT
    fallback = hosts[-1]
    hosts = [h for h in hosts if not _leave_out(h, last=h == fallback, query=query)]
    if not hosts:
        raise EmbedderUnavailable("no embed host answered the last query; asking again shortly")
    started = time.monotonic()
    resp = None
    for i, host in enumerate(hosts):
        last = i == len(hosts) - 1
        limits = _query_timeout(started, last=last) if query else timeout or _TIMEOUT
        # The fallback is our own Ollama, which holds one model: a request that waits there
        # makes room for itself. The models of the other machine are not ours to send away.
        room = llm_slot.insisting(payload["model"]) if host == fallback else nullcontext()
        try:
            with room:
                resp = httpx.post(f"{host}/api/embed", json=payload, timeout=limits)
            resp.raise_for_status()
            _mark_up(host)
            _served.host = host  # E2 telemetry: which configured host answered
            if i:
                # Observable on purpose: a silent fallback hides that the remote is gone.
                logger.warning("embed host %s unreachable; served by %s", hosts[0], host)
            break
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            # Cannot REACH this host — try the next one. The last one re-raises.
            #
            # TimeoutException, not just ConnectError: a machine that is off DROPS packets.
            # The long mark needs a fallback to serve meanwhile, so the last host has none.
            no_connect = isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
            _mark_down(host, query=query, long=no_connect and host != fallback)
            if last:
                raise _classify_embed_error(e, host) from e
        except httpx.HTTPError as e:
            # Reached it and it answered badly. The drain stops here: a rejected text would
            # be rejected anywhere. A query is not left without vectors because one host has
            # no memory or no model; the next one may be fine.
            error = _classify_embed_error(e, host)
            if last or not query or isinstance(error, ExtractionFailed):
                raise error from e
            _mark_down(host, query=True)
    # A 200 whose BODY is not the expected shape (Ollama emitting {"error":...} during a
    # restart, a proxy error page, wrong-length vectors) is a server-side anomaly, so
    # defer/retry: a raw KeyError would make the drain book it as a content failure.
    try:
        body = resp.json()
        # The embedder's time, apart from the local models' (PLAN.md §7.3): the first
        # configured host may be another machine; a later one is the fallback.
        kind = "embed" if host == preferred else "embed-fallback"
        llm_meter.record(payload.get("model"), body, kind)
        vectors = body["embeddings"]
        for v in vectors:
            if len(v) != settings.kb_embed_dim:
                raise ValueError(
                    f"embedding dim {len(v)} != configured KB_EMBED_DIM {settings.kb_embed_dim}"
                )
    except (KeyError, ValueError, TypeError) as e:
        raise EmbedderUnavailable(
            f"embedder returned unusable output: {e.__class__.__name__}: {e}"
        ) from e
    return vectors


def embed_one(text: str, *, timeout: httpx.Timeout | None = None) -> list[float]:
    return embed_texts([text], timeout=timeout)[0]


def embed_query(text: str, *, patient: bool = False) -> list[float]:
    """Embed a USER QUERY, applying ``KB_EMBED_QUERY_PREFIX`` when configured.

    Instruction-aware embedders (qwen3-embedding) are ASYMMETRIC: queries must
    carry an instruction prefix while documents are embedded plain. Misapplying
    it either way is a measured regression (docs/DATA_FLOW.md:
    without the query prefix qwen3-embedding retrieves worse than bge-m3;
    prefixed documents break the contract the model was trained with). So:
    every place a user query is embedded calls THIS; document/chunk/reembed
    paths call embed_texts/embed_one directly and must NEVER get the prefix.
    ``patient`` is for the nightly measurements (:data:`_PATIENT_TIMEOUT`).

    Routes through embed_one -> embed_texts by design: the test seams that fake
    either one intercept query embeds too (tests/test_embed_query_prefix.py).
    """
    _served.host = None  # E2: only a host that serves THIS call may be recorded
    # The interactive budget, not the drain's: this is the read path.
    limits = _PATIENT_TIMEOUT if patient else _QUERY_TIMEOUT
    vec = embed_one(settings.kb_embed_query_prefix + text, timeout=limits)
    host = getattr(_served, "host", None)
    _served.query = public_host(host) if host else None
    return vec
