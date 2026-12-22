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
from urllib.parse import urlsplit, urlunsplit

import httpx

from kbcore import llm_meter
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable, ExtractionFailed
from kbcore.unicode_safe import clean_obj

# Short keep-alive per OPS-1 — embedder loads on demand and unloads fast.
logger = logging.getLogger("kbcore.embed")

KEEP_ALIVE = "2m"
# The DRAIN budget. 120s used to be the ceiling here while every LLM call got
# 600s, and Ollama's own model-load budget is 300s — so the client gave up while
# the server was still legitimately loading, and the drain recorded a failure for
# a model that was about to be ready. Matching llm.py removes that mismatch.
_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
# Circuit breaker for the optional remote embed host. Seconds a host stays
# "down" after failing, before one call is allowed through to re-probe it. Short
# enough that a gaming box coming back is picked up within a minute or two;
# long enough that a drain does not pay the connect timeout on every call.
_HOST_DOWN_SECONDS = 90.0
_down_until: dict[str, float] = {}


def _is_down(host: str) -> bool:
    """True while ``host`` is inside its cooldown from a recent failure."""
    return time.monotonic() < _down_until.get(host, 0.0)


def _mark_down(host: str) -> None:
    """Open the breaker for ``host`` — logged once per trip, not per call."""
    if not _is_down(host):
        logger.warning("embed host %s marked down for %.0fs", host, _HOST_DOWN_SECONDS)
    _down_until[host] = time.monotonic() + _HOST_DOWN_SECONDS


def _mark_up(host: str) -> None:
    """Close the breaker after a success (the re-probe that got through)."""
    if _down_until.pop(host, None) is not None:
        logger.info("embed host %s is back", host)


def reset_host_health() -> None:
    """Forget all breaker state — for tests and for an explicit operator retry."""
    _down_until.clear()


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
    canon = ",".join(f"{round(x, 4) + 0.0:.4f}" for x in embed_query(FINGERPRINT_PROBE))
    return hashlib.sha256(canon.encode("ascii")).hexdigest()[:12]


# The INTERACTIVE budget. A user's kb_search must never inherit the drain's
# patience: a wedged embedder blocking a prompt for ten minutes is a worse
# failure than returning nothing. embed_query is the seam between the two, so
# the split lives there rather than in a global.
_QUERY_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def _classify_embed_error(e: httpx.HTTPError, host: str | None = None) -> Exception:
    """Connectivity (defer) vs content (bounded) for an embed HTTP failure.

    A 4xx shaped by a pathological chunk is deterministic → :class:`ExtractionFailed`
    (the queue drain bounds it via the attempts cap). Everything else — connect
    errors, timeouts, model-not-loaded, 5xx — is transient →
    :class:`EmbedderUnavailable`, deferred and retried, with the deferral cap as
    the escape hatch for a "transient" that never heals.
    """
    # Name the host that ACTUALLY failed. This used to hardcode settings.embed_url,
    # so a fallback failure reported the remote address and made a local problem
    # look like a network one — an hour of misdiagnosis waiting to happen.
    msg = f"embedding call to {host or settings.embed_url} failed: {e.__class__.__name__}: {e}"
    if isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code
        body = (e.response.text or "").lower()
        model_missing = status == 404 or ("model" in body and "not found" in body)
        if not model_missing and 400 <= status < 500:
            return ExtractionFailed(msg)
        return EmbedderUnavailable(msg)
    # A ReadTimeout used to be classified as ExtractionFailed on the theory that
    # it is "shaped by a pathological chunk" and therefore deterministic. That
    # holds when ONE chunk is pathological. It does not hold when the embedder
    # itself is starved: a drain hit 28 rows across three projects with this
    # identical error while the GPU sat at 0% and VRAM was full, and every one
    # was marked permanently failed after burning its attempts budget — for a
    # condition that would have cleared on its own.
    #
    # Treat it as transient. That is right for BOTH causes, because the deferral
    # counter already distinguishes them: an environmental stall heals and the
    # row drains later, while a genuinely pathological chunk keeps timing out and
    # mark_deferred escalates it to 'failed' at DEFERRAL_CAP. Deferring costs a
    # retry; misclassifying costs the row.
    return EmbedderUnavailable(msg)


def embed_texts(texts: list[str], *, timeout: httpx.Timeout | None = None) -> list[list[float]]:
    """Embed a batch of texts. Returns one ``KB_EMBED_DIM`` vector per text.

    ``timeout`` defaults to the drain budget; the read path passes the shorter
    interactive one so a stalled embedder cannot hold a user's prompt open.
    """
    if not texts:
        return []
    # httpx's json= encodes STRICT UTF-8, so one lone surrogate anywhere in the
    # batch raised UnicodeEncodeError before the request left — no caller may
    # crash an embed that way (incident 2026-10-18, kbcore.unicode_safe). The
    # boundaries upstream already clean, so a hit here names a NEW leak.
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
    # ours — the RTX box is a gaming desktop by day. So a remote embedder is a
    # PREFERENCE, never a dependency: if it cannot be reached we fall back to the
    # main host, which is slower under VRAM contention but always there. Only
    # CONNECTIVITY falls back; a 4xx is about the content and would fail
    # identically anywhere, so retrying it elsewhere just doubles the cost.
    hosts = configured_hosts()
    preferred = hosts[0] if hosts else None  # the meter tells it from a fallback
    # Skip a host known to be down. Failover WITHOUT memory retries the dead box on
    # every single call and pays the connect timeout each time: measured 2026-07-29,
    # 73 consecutive fallbacks x 10s = 12 minutes of a drain spent waiting on a
    # gaming PC, with the GPU sitting at 0% because the process was blocked on a
    # socket rather than computing. Never skip the LAST host — it is the fallback of
    # last resort, and a wrong "down" verdict there would fail the call outright.
    hosts = [h for i, h in enumerate(hosts) if i == len(hosts) - 1 or not _is_down(h)]
    resp = None
    for i, host in enumerate(hosts):
        try:
            resp = httpx.post(f"{host}/api/embed", json=payload, timeout=timeout or _TIMEOUT)
            resp.raise_for_status()
            _mark_up(host)
            _served.host = host  # E2 telemetry: which configured host answered
            if i:
                # Observable on purpose: a silent fallback would hide the remote
                # box being gone, which is the whole reason we made it observable.
                logger.warning("embed host %s unreachable; served by %s", hosts[0], host)
            break
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            # Cannot REACH this host — try the next one. The last one re-raises.
            #
            # TimeoutException, not just ConnectError: a machine that is powered
            # off or busy gaming DROPS packets rather than refusing them, so it
            # presents as a ReadTimeout, not a refused connection. Failing over
            # only on ConnectError meant the fallback never fired in the exact
            # scenario it was written for — verified against a dead LAN address,
            # which timed out at 48s and raised instead of falling back.
            _mark_down(host)
            if i == len(hosts) - 1:
                raise _classify_embed_error(e, host) from e
        except httpx.HTTPError as e:
            # Reached it and it answered badly (or timed out mid-request): that
            # is not a reachability problem, so failing over would just repeat it.
            # Clean domain error for CLI/MCP consumers; full trace stays in logs
            # (CLAUDE.md §Code style).
            raise _classify_embed_error(e, host) from e
    # A 200 whose BODY is not the expected shape (Ollama emitting {"error":...}
    # with 200 during a restart, a proxy error page, or wrong-length vectors) would
    # otherwise escape as a raw KeyError/JSONDecodeError/TypeError and the drain
    # would misfile a transient server hiccup as a content failure. Wrap it as
    # EmbedderUnavailable — a garbage 200 is a server-side anomaly → defer/retry,
    # matching the classification _classify_embed_error already claims (finding).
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


def embed_query(text: str) -> list[float]:
    """Embed a USER QUERY, applying ``KB_EMBED_QUERY_PREFIX`` when configured.

    Instruction-aware embedders (qwen3-embedding) are ASYMMETRIC: queries must
    carry an instruction prefix while documents are embedded plain. Misapplying
    it either way is a measured regression (docs/DATA_FLOW.md:
    without the query prefix qwen3-embedding retrieves worse than bge-m3;
    prefixed documents break the contract the model was trained with). So:
    every place a user query is embedded calls THIS; document/chunk/reembed
    paths call embed_texts/embed_one directly and must NEVER get the prefix.

    Routes through embed_one -> embed_texts by design — the test seams that
    fake embed_texts (tests/conftest.py fake_embeddings, autouse) and inject
    failures via embed_one intercept query embeds too. Asserted in
    tests/test_embed_query_prefix.py; do not inline an HTTP call here.
    """
    _served.host = None  # E2: only a host that serves THIS call may be recorded
    # The interactive budget, not the drain's: this is the read path.
    vec = embed_one(settings.kb_embed_query_prefix + text, timeout=_QUERY_TIMEOUT)
    host = getattr(_served, "host", None)
    _served.query = public_host(host) if host else None
    return vec
