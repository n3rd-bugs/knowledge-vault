"""kbcore.llm — Ollama /api/chat extractor client (PLAN.md §7.2, Invariant 8).

The nightly 14B extractor turns a session transcript into a list of grounded
knowledge items. ``keep_alive`` comes from ``settings.kb_llm_keep_alive`` (FINITE
seconds, never -1 — CLAUDE.md rule 8, corrected 2026-07-29). Transport failures →
:class:`ExtractorUnavailable`; malformed JSON is recovered / re-asked / salvaged in
:mod:`kbcore.llm_json` (incident 2026-09-12). Traces stay in logs.

Split 2026-12-22 (mechanical, nothing changed): the judge tasks live in
:mod:`kbcore.llm_judges`, verification and triage in :mod:`kbcore.llm_verify`;
every name is re-imported here, so ``llm.<name>`` still resolves and patches hold.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

import httpx

from kbcore import guide_prompt, llm_caps, llm_silence
from kbcore.config import settings
from kbcore.errors import ExtractionFailed, ExtractorUnavailable

# Documented seam: callers/tests resolve llm.parse_model_json / llm.JSON_COUNTERS.
from kbcore.llm_json import JSON_COUNTERS, parse_model_json, recover_items  # noqa: F401
from kbcore.llm_prompts import CONTRADICT_SYSTEM as _CONTRADICT_SYSTEM  # noqa: F401
from kbcore.llm_prompts import EVIDENCE_SYSTEM as _EVIDENCE_SYSTEM  # noqa: F401
from kbcore.llm_prompts import TRIAGE_SYSTEM as _TRIAGE_SYSTEM  # noqa: F401
from kbcore.unicode_safe import clean, clean_obj

logger = logging.getLogger("kbcore.llm")

# Extractor sampling: pin ONLY a fixed seed — determinism-for-retry comes from the
# seed, not from greedy decoding. Ollama's seed makes sampling reproducible at
# temperature > 0, so a row re-drained after partial progress (a crash mid-batch
# left N items committed) re-extracts the SAME titles/bodies and content-hash
# dedupe collapses the retry (Invariant 3). temperature=0 was DROPPED: the default
# extractor qwen3:14b runs in thinking mode, whose model card forbids greedy
# decoding (it degrades quality and can loop) — so we leave temperature at the
# model-card default and rely on the seed alone (review finding; KB item 313 was
# benchmarked at default sampling, which this restores).
EXTRACT_SEED = 42


def _draw_seed(*parts: str) -> int:
    """Deterministic per-content sampling seed for the nightly judge paths.

    The SAME inputs reproduce the SAME draw on every nightly re-judge, so a
    compatible-but-similar pair judged 'false' stays false forever instead of
    accumulating a per-night probability of a spurious 'true' (the one-way
    contradiction ratchet — review finding); DIFFERENT pairs get different seeds
    (no shared-RNG bias). Reproducible at temperature > 0 via Ollama's seed, so no
    greedy decoding is needed.
    """
    digest = hashlib.sha256("\x00".join(parts).encode()).digest()
    return EXTRACT_SEED + int.from_bytes(digest[:4], "big")


def _classify_extractor_error(e: httpx.HTTPError) -> Exception:
    """Split an httpx error into connectivity (defer) vs content (bounded) failure.

    Connectivity → :class:`ExtractorUnavailable` (Ollama down/restarting, model not
    pulled/loaded, a 5xx hiccup): the drain leaves the row pending and retries.
    Content/timeout → :class:`ExtractionFailed` (a per-row ReadTimeout on the long
    budget, or a 4xx shaped by this request): the drain bounds it with the attempts
    cap so a poison row can't retry every night forever (queue self-heal taxonomy).
    """
    msg = f"extraction call to {settings.ollama_url} failed: {e.__class__.__name__}: {e}"
    if isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code
        body = (e.response.text or "").lower()
        model_missing = status == 404 or ("model" in body and "not found" in body)
        if not model_missing and 400 <= status < 500:
            return ExtractionFailed(msg)  # bad request shaped by this row's content
        return ExtractorUnavailable(msg)  # model-not-loaded / 5xx → transient
    if isinstance(e, httpx.TimeoutException) and not isinstance(e, httpx.ConnectTimeout):
        if llm_silence.is_silent():
            return ExtractorUnavailable(msg)  # nobody gets an answer: not this row's fault
        return ExtractionFailed(msg)  # read timeout: THIS row is too heavy — bound it
    return ExtractorUnavailable(msg)  # connect errors and other transport failures


def _repeat_aborted(e: httpx.HTTPError) -> bool:
    """Ollama >= 0.40 ABORTS a degenerate reply (101 identical tokens in a row, in
    practice a whitespace run inside format=json) with HTTP 500 "prediction aborted,
    token repeat limit reached"; 0.31.1 cut it at 31 and answered 200 with the text so
    far. A CONTENT failure, not an outage: callers read it as an EMPTY reply, so the
    unparseable path applies (the extractor's one re-ask at seed+1, a judge's per-item
    failure), never the one that defers a whole group. The 500 carries no partial text,
    so item salvage cannot run on it as it did on 0.31.1 (upgrade 2026-10-25)."""
    return (
        isinstance(e, httpx.HTTPStatusError)
        and e.response.status_code == 500
        and "token repeat limit" in (e.response.text or "").lower()
    )


# The 14B can take a while on first-token; generous read timeout, tight connect.
_TIMEOUT = httpx.Timeout(600.0, connect=10.0)


def _keep_alive() -> int:
    """Per-call keep_alive from config (read at call time so tests/env can flip)."""
    return settings.kb_llm_keep_alive


# The prompt demands the grounded schema from §7.2. Every item MUST carry a
# ``quote`` that is a verbatim substring of the transcript — the caller
# re-validates and drops anything that is not (SEC-3 / ARCH-2). We only *ask*
# here; grounding is enforced downstream, never trusted from the model.
SYSTEM_PROMPT = (
    "You extract durable software-engineering knowledge from a chat transcript.\n"
    "Return STRICT JSON only, shaped exactly like:\n"
    '{"items": [{"type": "...", "title": "...", "body": "...", '
    '"quote": "<verbatim substring of the transcript>", "tags": ["lang:...", "hw:..."]}]}\n\n'
    "Rules:\n"
    "- type is one of: decision, note, qa, snippet, gotcha, bug, spec, pattern, "
    "runbook, config.\n"
    "- Capture decisions made, gotchas hit, reusable snippets, and bug/fix pairs. "
    "Skip greetings, tool output, and chit-chat.\n"
    "- quote MUST be copied character-for-character from the transcript (a real "
    "substring). If you cannot ground an item in an exact quote, omit that item.\n"
    "- title is one line; body is self-contained prose.\n"
    "- tags are lowercase, hyphenated, namespaced (lang:, hw:, protocol:, "
    "framework:, tool:, os:).\n"
    '- Return {"items": []} if there is nothing worth keeping.'
)


def extract_items(
    transcript_text: str,
    *,
    model: str | None = None,
    keep_alive: int | None = None,
    guide: str = "",
) -> list[dict[str, Any]]:
    """Call the extractor on a transcript and return the raw item dicts.

    The returned dicts are UNVALIDATED — the caller must verify each ``quote``
    is a verbatim substring of ``transcript_text`` before trusting the item.

    ``model`` / ``keep_alive`` are additive overrides for the pipeline-v2
    ensemble (WP-B2): extra extractors run with ``keep_alive=0`` so only the
    primary stays resident (Invariant 8). Both default to the settings-driven
    behavior — zero change when not passed. ``guide`` is what the owner wrote about
    the project (:mod:`kbcore.guide_prompt`): part of the instructions, not of the text.
    """
    if not transcript_text.strip():
        return []
    system = guide_prompt.for_reader(SYSTEM_PROMPT, guide)
    payload: dict[str, Any] = {
        "model": model or settings.kb_extract_model,
        "format": "json",
        "keep_alive": _keep_alive() if keep_alive is None else keep_alive,
        "stream": False,
        # num_ctx MUST be explicit: Ollama's runtime default (4K) silently
        # truncates the transcript and caps output mid-JSON (done_reason=length) —
        # bench 2026-07-18. The output cap rides along (llm_caps, KB 68363).
        "options": llm_caps.options(seed=EXTRACT_SEED),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": transcript_text},
        ],
    }

    def ask_again(hint: str) -> str:
        # The ONE re-ask (llm_json.recover_items): same model/keep_alive/num_ctx, seed+1.
        retry = {
            **payload,
            "options": {**payload["options"], "seed": EXTRACT_SEED + 1},
            "messages": [
                {"role": "system", "content": system + hint},
                payload["messages"][1],
            ],
        }
        return _extract_call(retry)

    return recover_items(payload["model"], _extract_call(payload), ask_again)


def _post(payload: dict[str, Any]) -> httpx.Response:
    """Send one request. A server that answers nobody is given up (:mod:`kbcore.llm_silence`)."""
    llm_silence.guard(payload)
    try:
        resp = llm_silence.send(payload, _TIMEOUT)
    except httpx.TransportError as e:
        llm_silence.unanswered(payload, e)
        raise
    llm_silence.reset()
    resp.raise_for_status()
    return resp


def _extract_call(payload: dict[str, Any]) -> str:
    """POST one extractor request; return the reply content (unparsed). Transport
    errors split via :func:`_classify_extractor_error`; a reply without a STRING
    ``message.content`` is content-deterministic (attempts-bounded, never deferred)."""
    try:
        resp = _post(payload)
    except httpx.HTTPError as e:
        if _repeat_aborted(e):
            logger.warning("extractor %s: token-repeat abort, read as empty", payload["model"])
            return ""
        raise _classify_extractor_error(e) from e
    try:
        content = llm_caps.reply(payload, resp.json(), "extractor")  # window cut: salvage
        if not isinstance(content, str):  # null/number/list: never a raw TypeError
            raise TypeError(f"message.content is {type(content).__name__}")
        return clean(content)  # resp.json() is a json.loads too (kbcore.unicode_safe)
    except (KeyError, ValueError, TypeError) as e:
        raise ExtractionFailed(
            f"extractor returned unparseable output: {e.__class__.__name__}: {e}"
        ) from e


def _chat(
    messages: list[dict[str, str]],
    *,
    json_format: bool,
    model: str | None = None,
    keep_alive: int | str | None = None,
    seed: int | None = None,
    think: bool | None = None,
    limit: int | None = None,
) -> str:
    """POST /api/chat; return the message content ('' for some length cuts: llm_caps).

    ``keep_alive`` defaults to ``settings.kb_llm_keep_alive`` (None sentinel →
    resolved at call time; a FINITE residency, Invariant 8). Callers may override
    it per call.

    ``seed`` (optional) pins Ollama sampling so a re-run reproduces the same draw —
    the nightly judge paths pass a per-content seed so their verdicts stop drifting
    night to night (review finding). None leaves sampling unseeded.

    ``think`` (review #8 H3) is INERT unless set: Ollama's ``think`` key is emitted
    ONLY when it is a real bool, so a caller that does not pass it sends the
    byte-identical request it always did. Never a per-model policy.

    ``limit``: the most tokens that a good reply can need, where that is known to be few. One
    that reaches it has run away and reads as empty (llm_caps).
    """
    payload: dict[str, Any] = {
        "model": model or settings.kb_extract_model,
        "keep_alive": _keep_alive() if keep_alive is None else keep_alive,
        "stream": False,
        "messages": messages,
    }
    if json_format:
        payload["format"] = "json"
    if think is not None:
        payload["think"] = think
    # Same explicit-num_ctx rule as extract_items: the runtime default truncates
    # long judge/summary inputs and cuts output mid-JSON (bench 2026-07-18).
    payload["options"] = llm_caps.options(limit)  # + the output cap (KB 68363)
    if seed is not None:
        payload["options"]["seed"] = seed
    try:
        resp = _post(payload)
        return clean_obj(llm_caps.reply(payload, resp.json(), "chat"))  # see _extract_call
    except httpx.HTTPError as e:
        if _repeat_aborted(e):
            logger.warning("chat %s: token-repeat abort, read as empty", payload["model"])
            return ""
        raise ExtractorUnavailable(
            f"extraction call to {settings.ollama_url} failed: {e.__class__.__name__}: {e}"
        ) from e
    except (KeyError, ValueError, TypeError) as e:
        raise ExtractorUnavailable(
            f"extractor returned unusable output: {e.__class__.__name__}: {e}"
        ) from e


def chat(
    messages: list[dict[str, str]],
    *,
    json_format: bool = False,
    model: str | None = None,
    keep_alive: int | str | None = None,
    seed: int | None = None,
    think: bool | None = None,
) -> str:
    """Public single-shot chat (deep search, same-fact judge). Same contract as ``_chat``."""
    return _chat(
        messages,
        json_format=json_format,
        model=model,
        keep_alive=keep_alive,
        seed=seed,
        think=think,
    )


from kbcore.llm_judges import (  # noqa: E402, F401
    _SUMMARIZE_SYSTEM,
    _VERDICT_WORDS,
    _pair_judge_kwargs,
    ask_contradict,
    evidence_side,
    items_contradict,
    parse_contradict,
    summarize_items,
)
from kbcore.llm_verify import (  # noqa: E402, F401
    _TRIAGE_BODY_CAP,
    _VERIFY_SYSTEM,
    QUICK_CHECKS,
    TRIAGE_ACTIONS,
    _validate_triage,
    quick_check,
    triage_extraction,
    verify_item,
)
