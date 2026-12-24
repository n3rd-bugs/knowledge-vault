"""kbcore.llm_caps — an output-token cap on every Ollama generation request (KB 68363).

No request used to carry ``options.num_predict``, and Ollama 0.40 keeps generating a
reply that never emits EOS — context-shifting past ``num_ctx`` on the models that
shift (the runner starts every model with ``--context-shift``; the multimodal ones,
gemma4/gemma3/bonsai, stop at the window instead) — for as long as the client waits.
On 2026-11-15 a granite4.1:8b judge reply ran 10 minutes (three context shifts, ~30k
tokens) into httpx's 600 s read timeout; :func:`kbcore.llm._chat` read the ReadTimeout
as an OUTAGE and the ensemble abandoned that model's 70 remaining judgements
(:mod:`kbworker.judging`). The judge draws are seeded per content, so a fail-closed
judgement would defer the same way every night.

With the cap (:attr:`~kbcore.config_llm.LLMSettings.llm_num_predict`, by default the
context window) Ollama stops the reply and answers 200 with ``done_reason="length"`` —
probed 2026-11-17 on 0.40.11, also across context shifts. A reply stopped that way is a
CONTENT failure, never an outage, delivered through each caller's existing empty or
unparseable path (the precedent is the token-repeat abort, :func:`kbcore.llm._repeat_aborted`):

- stopped at the CAP, it reads as EMPTY. It ran away, and at the default cap it ran past
  a context shift, so its tail was written without the prompt and nothing in it can be
  trusted: the extractor re-asks at seed+1, a judge fails that item, evidence records
  no verdict, contradiction has none, triage asks the next seed and then rests the row;
- stopped at the context WINDOW (a model that does not shift), a JSON reply reaches its
  caller as cut — the whole of it was written with the prompt in view, so the parser
  decides (the extractor salvages its complete items; a judge's verdict counts only if
  its object closed before the cut)
  — while a free-text reply (a topic summary, a deep-search answer) reads as EMPTY,
  because a cut text cannot be told from a whole one: the summary step skips an empty
  body and deep search fails the job without saving.

Thinking tokens COUNT toward the cap (gemma4:12b, qwen3:14b and bonsai-2:27b think by
default when ``think`` is unset), which is why it defaults to the whole window. Every
cut is logged at WARNING. A consolidation run resets the counts at its start
(:func:`kbworker.run_report.reset_run_stats`) and its report carries its own as
``llm_reply_cut``; cuts outside a run (kb-mcp's deep search, the CLI) are logged only.
"""

from __future__ import annotations

import logging
from typing import Any

from kbcore import llm_meter
from kbcore.config import settings

logger = logging.getLogger(__name__)

# Process-local cut counts, keyed "<kind>_cap" / "<kind>_window" (kind: extractor|chat).
CUT_COUNTERS: dict[str, int] = {}


def options(limit: int | None = None, **extra: Any) -> dict[str, Any]:
    """Ollama ``options`` for one generation request: ``extra`` (a seed), the context
    window, and the output cap: the setting (none when ``KB_LLM_NUM_PREDICT`` < 0) or the
    ``limit`` of a question with a short answer, whichever is smaller."""
    opts = {**extra, "num_ctx": settings.kb_llm_num_ctx}
    if caps := [cap for cap in (settings.llm_num_predict, limit) if cap is not None]:
        opts["num_predict"] = min(caps)
    return opts


def reply(payload: dict[str, Any], data: Any, kind: str) -> Any:
    """``message.content`` of one Ollama reply, or '' for a length-cut reply that must
    read as empty (module docstring: every CAP cut, and a free-text WINDOW cut).

    Raises KeyError/TypeError on a malformed body exactly as the inline
    ``data["message"]["content"]`` it replaced did, so the callers' handlers still apply.
    """
    llm_meter.record(payload.get("model"), data, kind)  # the run's model time (PLAN.md §7.3)
    content = data["message"]["content"]
    if data.get("done_reason") != "length":
        return content
    cap = (payload.get("options") or {}).get("num_predict")
    count = data.get("eval_count")
    at_cap = bool(cap) and (not isinstance(count, int) or count >= cap)
    where = "cap" if at_cap else "window"
    empty = at_cap or "format" not in payload
    CUT_COUNTERS[f"{kind}_{where}"] = CUT_COUNTERS.get(f"{kind}_{where}", 0) + 1
    logger.warning(
        "%s %s: reply cut at the %s (%s token(s) generated, cap %s); %s",
        kind,
        payload.get("model"),
        "output cap" if at_cap else "context window",
        count,
        cap if cap else "none",
        "read as empty" if empty else "the cut JSON goes to its parser",
    )
    return "" if empty else content


def take_counts() -> dict[str, int]:
    """The cut counts since the last call, then reset them."""
    out = dict(CUT_COUNTERS)
    CUT_COUNTERS.clear()
    return out
