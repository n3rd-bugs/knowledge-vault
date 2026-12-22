"""kbcore.llm_judges — the judge-style model tasks: topic summaries, the evidence side of a
contradiction, and contradiction verdicts.

Split from :mod:`kbcore.llm` (mechanical move, 2026-12-22) to make room under the
300-line ratchet; nothing changed. :mod:`kbcore.llm` re-imports every name, and a call
to a name that tests patch on :mod:`kbcore.llm` goes through that module at call time,
so the patch still takes effect.
"""

from __future__ import annotations

from typing import Any

from kbcore import judge_fit
from kbcore.config import settings

# Documented seam: callers/tests resolve llm.parse_model_json / llm.JSON_COUNTERS.
from kbcore.llm_json import JSON_COUNTERS, parse_model_json, recover_items  # noqa: F401
from kbcore.llm_prompts import CONTRADICT_SYSTEM as _CONTRADICT_SYSTEM  # noqa: F401
from kbcore.llm_prompts import EVIDENCE_SYSTEM as _EVIDENCE_SYSTEM  # noqa: F401

_SUMMARIZE_SYSTEM = (
    "You write a concise, factual summary of what a project knows about one topic, "
    "grounded ONLY in the items provided. Preserve specific identifiers, values, part "
    "numbers, and decisions verbatim; do not speculate or add outside facts. One or two "
    "short paragraphs, no preamble."
)


def summarize_items(topic: str, items: list[dict[str, Any]]) -> str:
    """Grounded synthesis of a topic's source items into a summary body (§7.3 step 2)."""
    from kbcore import llm

    if not items:
        return ""
    corpus = "\n\n".join(f"### {it.get('title', '')}\n{it.get('body', '')}".strip() for it in items)
    content = llm._chat(
        [
            {"role": "system", "content": _SUMMARIZE_SYSTEM},
            {
                "role": "user",
                "content": f"Topic: {topic}\n\nItems:\n{corpus}\n\nWrite the summary.",
            },
        ],
        json_format=False,
    )
    return content.strip()


def evidence_side(
    a_title: str, a_body: str, b_title: str, b_body: str, c_title: str, c_body: str
) -> str | None:
    """Which side of a contradiction the candidate item supports: 'a'|'b'|'neither', or
    None when the reply names NO side (KB 68380: a window cut mid-think reads '', or the
    reply is unparseable, not an object, or has no ``side``) — a judgement nobody made,
    which :mod:`kbcore.evidence` keeps apart from a considered 'neither'. Any other side
    word is 'neither'. Never raises on content; network failures surface as
    :class:`ExtractorUnavailable`. The request is fitted to the window
    (:func:`kbcore.judge_fit.evidence_messages`); the seed is the original texts'."""
    from kbcore import llm

    content = llm._chat(
        judge_fit.evidence_messages(a_title, a_body, b_title, b_body, c_title, c_body),
        json_format=True,
        seed=llm._draw_seed(a_title, a_body, b_title, b_body, c_title, c_body),
    )
    try:
        data = parse_model_json(content)
    except (ValueError, TypeError):
        return None
    side = str(data.get("side") or "").strip().lower() if isinstance(data, dict) else ""
    return (side if side in ("a", "b") else "neither") if side else None


def _pair_judge_kwargs() -> dict[str, Any]:
    """Model + ``think`` for the SAME-FACT pair judge (``twin_judge.judge_same_fact``,
    review #8 H3); :func:`items_contradict` has its own seat. Empty ``KB_PAIR_JUDGE_MODEL``
    ⇒ the extract model with ``think`` unset: the byte-identical incumbent request."""
    return {"model": settings.pair_judge_model, "think": settings.pair_judge_think}


def items_contradict(a_title: str, a_body: str, b_title: str, b_body: str) -> bool | None:
    """The CONTRADICTION seat's THREE-state verdict on two items (§7.3 step 3; the seat
    falls back to the pair seat, then the extractor): True / False, or None when the reply
    carries none (:func:`parse_contradict`) — never a silent False, so the nightly does not
    memorize it (KB 55589). The request is fitted to the window
    (:func:`kbcore.judge_fit.contradict_messages`; seeds from the original texts) and is
    the precision gate's, byte for byte. Network failures raise ExtractorUnavailable."""
    from kbcore import llm

    return llm.ask_contradict(
        judge_fit.contradict_messages(a_title, a_body, b_title, b_body),
        llm._draw_seed(a_title, a_body, b_title, b_body),
        model=settings.contradiction_judge_model,
        think=settings.contradiction_judge_think,
    )


def ask_contradict(
    messages: list[dict], seed: int, *, model: str | None, think: bool | None
) -> bool | None:
    """Ask a contradiction request, ONCE more at seed+1 when the reply carries no verdict
    (the extractor's re-ask): the seats think first, and an unlucky long draw can loop or
    run out of room where another draw answers. Production and the seat bench both ask
    this way, so the bench measures the verdict the nightly gets."""
    from kbcore import llm

    for draw in (seed, seed + 1):
        content = llm._chat(messages, json_format=True, seed=draw, model=model, think=think)
        if (verdict := llm.parse_contradict(content)) is not None:
            return verdict
    return None


_VERDICT_WORDS = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}


def parse_contradict(content: str) -> bool | None:
    """Strict reading of a contradiction reply (was the precision gate's): a JSON bool, an
    int 0/1, or one of :data:`_VERDICT_WORDS` (format=json can stringify a bool, and
    ``bool("false")`` is True); anything else — unparseable, empty, not an object, a
    missing or odd ``contradict`` — is None, no verdict."""
    try:
        data = parse_model_json(content)
    except (ValueError, TypeError):
        return None
    val = data.get("contradict") if isinstance(data, dict) else None
    if isinstance(val, bool):
        return val
    if type(val) is int and val in (0, 1):
        return val == 1
    return _VERDICT_WORDS.get(val.strip().lower()) if isinstance(val, str) else None


# --- Factored verifier (pipeline v2 WP-B1, owner decision 2026-07-18) ---------
# The judge sees ONLY the transcript and the item's title/body — never the
# grounding span, never which model produced the item. Factored setups measured
# -77% hallucinated entities; our probe test: a qwen3:14b judge caught 6/6
# fabricated items while approving the real ones (bench 2026-07-18).
