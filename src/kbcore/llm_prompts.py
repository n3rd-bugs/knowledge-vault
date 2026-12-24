"""kbcore.llm_prompts — system prompts split out of :mod:`kbcore.llm` (size ratchet).

:mod:`kbcore.llm` re-imports each one under its old private name for its readers; since
KB 55589 the pair-judge requests are built from THIS module by :mod:`kbcore.judge_fit`, so
patching ``llm._EVIDENCE_SYSTEM`` / ``llm._CONTRADICT_SYSTEM`` no longer changes a request.

EVIDENCE (2026-10-26, KB 55038). The nightly evidence step (:mod:`kbcore.evidence`)
asks, for each neighbour of a queued contradiction, which side it supports, and a
lopsided tally becomes a suggested resolution. The old prompt let the judge credit a
side to items about a RELATED but different situation: on 82 blind-labelled cases
gemma4:12b gave a wrong side 35 times (qwen3:14b 25), and one such tally suggested
retiring the CURRENT item of a stale-vs-current pair (row 14559, KB 55037). This text
cut that to 14 (qwen3 8) and, on 152 held-out cases, changed 18 answers of which 14
were right; it is shipped verbatim as benched — reword it only with a new bench.

CONTRADICT (moved 2026-10-27, KB 55589) so :mod:`kbcore.judge_fit` can measure the
contradiction request without importing :mod:`kbcore.llm`; the text is unchanged.

TRIAGE (moved 2026-11-18, KB 68379, for llm.py's ratchet room); the text is unchanged.

QUICK (2026-12-24): the short questions of ``KB_JUDGE_QUICK``, asked without thinking. Naming the
difference, or writing down each fact beside what the transcript says of it, takes the place of the
hidden thoughts. Bench: 120 notes with one planted error, and 771 real ones of October of which
382 are worth keeping. The support question lets 30 errors pass with thinking (6 s a note; it
refused none of the 124 good notes that it was asked about) and 60 without. "differs" lets 33 pass
and refuses 2 good notes (1 s), "differs" and "facts" together 24 and 8 (3 s). Reword them only
with a new bench.
"""

from __future__ import annotations

CONTRADICT_SYSTEM = (
    "You compare two knowledge items and decide whether they factually CONTRADICT — "
    "state incompatible facts or decisions about the same thing (not merely different "
    'topics). Answer STRICT JSON only: {"contradict": true} or {"contradict": false}. '
    "If you are unsure, answer false."
)

EVIDENCE_SYSTEM = (
    "Two knowledge items (A and B) were flagged as contradicting each other. You are given "
    'a third item as evidence. Answer "a" only if the evidence states or directly implies '
    "the specific point on which A differs from B in A's favour (including a later state, "
    'fix or measured result that settles it as A says); answer "b" likewise for B. Answer '
    '"neither" if the evidence is about a related but different situation, project, '
    "component or time; if it only repeats what A and B both say; if it is ambiguous; or "
    'if it supports both. When unsure, answer "neither". Answer STRICT JSON only: {"side": '
    '"a"} or {"side": "b"} or {"side": "neither"}.'
)

TRIAGE_SYSTEM = (
    "You triage ONE machine-extracted knowledge item that awaits human review. "
    "Answer STRICT JSON only, shaped exactly like:\n"
    '{"action": "keep", "dup_of": null, "rationale": "<one sentence>"}\n'
    "Rules:\n"
    '- action is one of: "keep", "reject_noise", "reject_duplicate".\n'
    "- keep: durable, self-contained engineering knowledge (a decision, gotcha, "
    "bug/fix pair, config, reusable snippet).\n"
    "- reject_noise: chit-chat, transient status, tool output, or content that is "
    "meaningless outside its original session.\n"
    "- reject_duplicate: the SAME knowledge already exists in one of the listed "
    "similar items; set dup_of to that item's integer id. dup_of MUST be one of "
    "the listed ids — if none matches, use keep.\n"
    "- If unsure, answer keep. rationale is one short sentence."
)

QUICK_DIFFERS_SYSTEM = (
    "You check ONE knowledge item against the work transcript it was taken from.\n"
    "You are given the transcript and the item (its title and body).\n"
    "Answer STRICT JSON only, with these keys in this order:\n"
    '{"says": "<words of the transcript>", "differs": "<the difference>" or null, '
    '"supported": true or false}\n'
    "Rules:\n"
    "- says: copy the words of the transcript that the item's main claim rests on, at most 25 "
    'words; "" if there are none.\n'
    "- differs: compare the item with the transcript, one thing after the other: each number and "
    "unit, each name (part, file, function, service, person), the direction (raised or lowered, "
    "on or off), the cause, and the state (proposed, planned, done, tested). Name the first thing "
    "that the item says differently from the transcript; null if nothing differs. A detail that "
    "the transcript only leaves out is not a difference.\n"
    "- supported is true only if the transcript contains evidence for the item's claim and "
    "differs is null."
)

QUICK_FACTS_SYSTEM = (
    "You check ONE knowledge item against the work transcript it was taken from. The item was "
    "written by another model, which sometimes changes a detail: a number, a unit, a name, a "
    "version, a date, who did it, on or off, before or after, must or must not, the cause, or a "
    "condition.\n"
    "Go through the facts of the item one at a time and find what the transcript says about "
    "each.\n"
    "Answer STRICT JSON only, shaped exactly like:\n"
    '{"facts": [{"item": "<a fact of the item, at most 12 words>", "transcript": "<what the '
    'transcript says about it, in its own words, at most 15 words, or: nothing>", '
    '"same": true}], "supported": true, "reason": "<one short sentence>"}\n'
    "Rules:\n"
    "- List the 2 to 5 facts that matter most: first every number, name and value, then who, "
    "when, cause and condition.\n"
    "- same is false if the transcript says something else about it or nothing at all.\n"
    "- supported is false if any fact that matters is not the same. Other words for the same "
    "thing are the same."
)
