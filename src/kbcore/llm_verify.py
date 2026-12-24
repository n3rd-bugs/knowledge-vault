"""kbcore.llm_verify — item verification and the triage suggestion for an extraction.

Split from :mod:`kbcore.llm` (mechanical move, 2026-12-22) to make room under the
300-line ratchet; nothing changed. :mod:`kbcore.llm` re-imports every name, and a call
to a name that tests patch on :mod:`kbcore.llm` goes through that module at call time,
so the patch still takes effect.
"""

from __future__ import annotations

from typing import Any

from kbcore import guide_prompt
from kbcore.errors import ExtractionFailed

# Documented seam: callers/tests resolve llm.parse_model_json / llm.JSON_COUNTERS.
from kbcore.llm_json import JSON_COUNTERS, parse_model_json, recover_items  # noqa: F401
from kbcore.llm_prompts import CONTRADICT_SYSTEM as _CONTRADICT_SYSTEM  # noqa: F401
from kbcore.llm_prompts import EVIDENCE_SYSTEM as _EVIDENCE_SYSTEM  # noqa: F401
from kbcore.llm_prompts import QUICK_DIFFERS_SYSTEM, QUICK_FACTS_SYSTEM
from kbcore.llm_prompts import TRIAGE_SYSTEM as _TRIAGE_SYSTEM

_VERIFY_SYSTEM = (
    "You judge whether a knowledge item's claim is supported by a work transcript.\n"
    "You are given the transcript and ONE item (its title and body).\n"
    "Answer STRICT JSON only, shaped exactly like:\n"
    '{"supported": true, "reason": "<one sentence>"}\n'
    "Rules:\n"
    "- supported is true only if the transcript contains evidence for the item's "
    "claim (its identifiers, values, decisions, and causal statements).\n"
    "- unsupported means the transcript does not contain evidence for the claim.\n"
    "- reason is one short sentence."
)


#: The short questions that ``kb_judge_quick`` can name (:func:`quick_check`).
QUICK_CHECKS = {"differs": QUICK_DIFFERS_SYSTEM, "facts": QUICK_FACTS_SYSTEM}
#: The longest good reply to one of them had 947 tokens. One in 350 goes on without an end, and
#: took 105 seconds until the window was full; asked again, it is as short as the others.
QUICK_REPLY_TOKENS = 2048


def _ask_support(
    system: str,
    title: str,
    body: str,
    transcript: str,
    *,
    judge_model: str | None,
    keep_alive: int | None,
    think: bool | None,
    last_line: str,
    limit: int | None = None,
) -> dict[str, Any]:
    """The judge's reply with a boolean ``supported``. A reply without one is asked ONCE more at
    the next seed: the failure belongs to the draw, not to the item (a judge that thinks first
    can run out of room). Two of them raise :class:`ExtractionFailed`."""
    from kbcore import llm

    item = f"Item title: {title}\nItem body: {body}"
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Transcript:\n{transcript}\n\n{item}\n\n{last_line}"},
    ]
    seed, problem = llm._draw_seed(title, body), ""
    for draw in (seed, seed + 1):
        content = llm._chat(
            messages,
            json_format=True,
            model=judge_model,
            keep_alive=keep_alive,
            seed=draw,
            think=think,
            limit=limit,
        )
        try:
            parsed = parse_model_json(content)
        except (ValueError, TypeError) as e:
            problem = f"verifier returned unparseable output: {e.__class__.__name__}: {e}"
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("supported"), bool):
            return parsed
        problem = "verifier verdict lacks a boolean 'supported' field"
    raise ExtractionFailed(problem)


def verify_item(
    title: str,
    body: str,
    transcript: str,
    *,
    judge_model: str | None = None,
    keep_alive: int | None = None,
    think: bool | None = None,
    guide: str = "",
) -> dict[str, Any]:
    """Factored support verdict for one extracted item: does the transcript back it?

    Returns ``{"supported": bool, "reason": str}``. Strict parsing: malformed or
    unparseable output — including a non-bool ``supported`` (the string "true", a
    number) — is no verdict, NEVER coerced to a truthy one (:func:`_ask_support` asks
    twice, then raises :class:`ExtractionFailed`; the caller isolates the item).
    Connectivity failures surface as
    :class:`ExtractorUnavailable` via ``_chat``. Deterministic per-content seed
    (:func:`_draw_seed`) so re-judging the same item reproduces the same draw;
    ``judge_model``/``keep_alive``/``think`` default to the settings-driven behavior.
    ``guide`` explains the project's names to the judge (:mod:`kbcore.guide_prompt`).
    """
    parsed = _ask_support(
        guide_prompt.for_judge(_VERIFY_SYSTEM, guide),
        title,
        body,
        transcript,
        judge_model=judge_model,
        keep_alive=keep_alive,
        think=think,
        last_line="Answer with the JSON verdict.",
    )
    reason = " ".join(str(parsed.get("reason") or "").split())
    return {"supported": parsed["supported"], "reason": reason}


def quick_check(
    question: str,
    title: str,
    body: str,
    transcript: str,
    *,
    judge_model: str | None = None,
    keep_alive: int | None = None,
    guide: str = "",
) -> dict[str, Any]:
    """One of :data:`QUICK_CHECKS`, never with thinking. Same contract as :func:`verify_item`.

    A difference that the reply names, or a fact that is not the same, counts as a no, also when
    it says "supported" beside it.
    """
    parsed = _ask_support(
        guide_prompt.for_judge(QUICK_CHECKS[question], guide),
        title,
        body,
        transcript,
        judge_model=judge_model,
        keep_alive=keep_alive,
        think=False,
        last_line="Answer with the JSON.",
        limit=QUICK_REPLY_TOKENS,
    )
    facts = parsed.get("facts") if isinstance(parsed.get("facts"), list) else []
    changed = any(isinstance(f, dict) and f.get("same") is False for f in facts)
    difference = " ".join(str(parsed.get("differs") or "").split())
    if difference.lower().rstrip(".") in ("null", "none", "nothing"):  # the word, not the value
        difference = ""
    return {
        "supported": parsed["supported"] and not changed and not difference,
        "reason": difference or " ".join(str(parsed.get("reason") or "").split()),
    }


# --- Review-queue triage (WP-2, owner decision 2026-07-18) --------------------
# The nightly 14B SUGGESTS a disposition per pending unverified extraction; a
# human applies suggestions in bulk. The model never archives anything itself.

TRIAGE_ACTIONS = ("keep", "reject_noise", "reject_duplicate")

_TRIAGE_BODY_CAP = 2000  # chars of item body shown to the judge (short prompt)


def _validate_triage(parsed: Any, similar_ids: set[int]) -> dict[str, Any] | None:
    """Hard-validate a parsed triage verdict; ``None`` = no usable suggestion.

    A stored suggestion later drives a bulk archive (once a HUMAN applies it),
    so nothing loose survives: ``action`` must be in :data:`TRIAGE_ACTIONS`,
    and a reject_duplicate's ``dup_of`` must be one of the ACTUALLY-PRESENTED
    similar ids — a hallucinated id must never mark anything duplicate (returns
    None rather than degrading). ``dup_of`` is meaningful only for
    reject_duplicate and is nulled otherwise.
    """
    if not isinstance(parsed, dict):
        return None
    action = str(parsed.get("action") or "").strip().lower()
    if action not in TRIAGE_ACTIONS:
        return None
    dup_of: int | None = None
    if action == "reject_duplicate":
        raw = parsed.get("dup_of")
        if isinstance(raw, bool) or not isinstance(raw, int):
            try:  # tolerate a stringified int; anything else is unusable
                raw = int(str(raw).strip())
            except (TypeError, ValueError):
                return None
        if raw not in similar_ids:
            return None
        dup_of = raw
    rationale = " ".join(str(parsed.get("rationale") or "").split())[:300]
    return {"action": action, "dup_of": dup_of, "rationale": rationale}


def triage_extraction(
    item: dict[str, Any], similar: list[dict[str, Any]], usage_count: int, attempt: int = 0
) -> dict[str, Any] | None:
    """One triage SUGGESTION for a pending unverified extraction, or ``None``.

    Owner decision 2026-07-18: the LLM only suggests; applying is always an
    explicit human action, so a malformed/hallucinated verdict returns None
    (validated by :func:`_validate_triage`) instead of ever driving an archive.
    ``similar`` entries are ``{id, title, similarity, status}`` dicts — the dup
    candidates offered to the judge. Deterministic per-content seed via
    :func:`_draw_seed`, so re-triaging the same row reproduces the same draw; a draw
    with no usable verdict is asked ONCE more at the next seed, and a row rested after
    ``attempt`` failed attempts (:mod:`kbcore.triage_rest`) gets two fresh draws, seed
    +2*attempt and +1 (KB 68379). No draw parseable raises :class:`ExtractionFailed`;
    connectivity failures surface as :class:`ExtractorUnavailable` via ``_chat``. A
    verdict from any draw but the production seed carries ``draw`` (its offset).
    """
    from kbcore import llm

    title = str(item.get("title") or "")
    body = str(item.get("body") or "")[:_TRIAGE_BODY_CAP]
    tags = ", ".join(t for t in (item.get("tags") or []) if isinstance(t, str)) or "-"
    sim_lines = (
        "\n".join(
            f"- id {s['id']}: {s['title']} (similarity {s['similarity']:.3f}, status {s['status']})"
            for s in similar
        )
        or "(none)"
    )
    # Audit 2026-07-26 FIX 2: identifiers the item cites that resolve to nothing
    # (kbcore.ref_check) — the strongest machine-checkable confabulation signal.
    unresolved = ", ".join(str(r) for r in (item.get("unresolved_refs") or []))
    unresolved_line = (
        f"Identifiers cited by this item that do NOT exist in the repo, the installed "
        f"hooks, or the config: {unresolved}\n\n"
        if unresolved
        else ""
    )
    doubted_line = (
        "A second model read the session transcript and found no support for this item's claim. "
        "It can be wrong, and you do not have the transcript.\n\n"
        if item.get("doubted")
        else ""
    )
    user = (
        f"Item under review:\n"
        f"type: {item.get('type')}\n"
        f"project: {item.get('project')}\n"
        f"title: {title}\n"
        f"tags: {tags}\n"
        f"body:\n{body}\n\n"
        f"{unresolved_line}{doubted_line}"
        f"Times this item was recalled by a user: {usage_count}\n\n"
        f"Similar existing items:\n{sim_lines}\n\n"
        f"Answer with the JSON verdict."
    )
    messages = [{"role": "system", "content": _TRIAGE_SYSTEM}, {"role": "user", "content": user}]
    seed = llm._draw_seed(title, body, ",".join(str(s["id"]) for s in similar))
    ids, unparseable = {s["id"] for s in similar}, []
    for draw in (2 * attempt, 2 * attempt + 1):
        content = llm._chat(messages, json_format=True, seed=seed + draw)
        try:
            verdict = llm._validate_triage(parse_model_json(content), ids)
        except (ValueError, TypeError) as e:
            unparseable.append(f"{e.__class__.__name__}: {e}")
            continue
        if verdict is not None:
            return {**verdict, "draw": draw} if draw else verdict
    if len(unparseable) == 2:  # no draw gave JSON at all: content, never an outage
        raise ExtractionFailed(f"triage returned unparseable output: {unparseable[-1]}")
    return None
