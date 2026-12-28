"""kbworker.digest_recency_lines — the contradictions in the digest: judged, resolved, held.

Its own small module because kbworker.digest_lines sits at the 300-line cap.
Rendering only, like every digest line: the numbers come from the run's counts
(:mod:`kbworker.evidence_step`'s stats, the contradiction step's KB 55589 counts), and
a run that does not carry them — or holds nothing — contributes NO line. Pure ASCII
(ntfy to a phone). The line about newly verified items lives here for the same reason.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _count(counts: Mapping[str, Any], key: str) -> int:
    value = counts.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


PAIRS_SHOWN = 5  # pairs named in one line of the push; the report's meta has them all


def contradiction_lines(counts: Mapping[str, Any]) -> list[str]:
    """Up to three lines: pairs judged; resolved and held by the guards; held by the judge."""
    made = (judged_line(counts), auto_resolve_held_line(counts), judge_held_line(counts))
    return [line for line in made if line]


def _resolved(counts: Mapping[str, Any]) -> str | None:
    """``auto-resolved: 2 (kept 101 over 99, 205 over 203)`` — what evidence settled since the
    last report (kbcore.review_since). ``kb review restore <second id> --apply`` undoes one."""
    pairs = counts.get("auto_resolved_pairs")
    if not isinstance(pairs, list) or not pairs:
        return None
    return f"auto-resolved: {len(pairs)} (kept {_named(pairs, 'over')})"


def _named(pairs: list[list[int]], word: str) -> str:
    """The first pairs with ``word`` between their numbers, and how many more there are."""
    shown = ", ".join(f"{one} {word} {other}" for one, other in pairs[:PAIRS_SHOWN])
    return shown + (f", +{len(pairs) - PAIRS_SHOWN} more" if len(pairs) > PAIRS_SHOWN else "")


def replaced_line(counts: Mapping[str, Any]) -> str | None:
    """``verified replaced by unverified: 2 (99 -> 101, 203 -> 205)`` since the last report."""
    pairs = counts.get("unverified_replacements")
    if not isinstance(pairs, list) or not pairs:
        return None
    return f"verified replaced by unverified: {len(pairs)} ({_named(pairs, '->')})"


def auto_resolve_held_line(counts: Mapping[str, Any]) -> str | None:
    """``auto-resolve held: N (would retire the newer item)``, with ``+M tonight``
    when this run held new pairs — the open contradiction pairs awaiting the
    owner because evidence alone would have retired the NEWER observation, a verified
    item for an unverified one, or one that the owner had brought back (counted with the
    verified ones). The pairs it did resolve lead the line."""
    newer, verified = (
        max(_count(counts, f"{key}_open"), _count(counts, key))
        for key in ("auto_resolve_held", "auto_resolve_verified_held")
    )
    tonight = _count(counts, "auto_resolve_held") + _count(counts, "auto_resolve_verified_held")
    parts = [_resolved(counts)]
    if newer or verified:
        what = f"would retire {'a verified or restored' if verified else 'the newer'} item"
        if newer and verified:
            what = f"{newer} would retire the newer item, {verified} a verified or restored one"
        new = f"+{tonight} tonight; " if tonight else ""
        parts.append(f"auto-resolve held: {newer + verified} ({new}{what})")
    return "; ".join(p for p in parts if p) or None


def judge_held_line(counts: Mapping[str, Any]) -> str | None:
    """``auto-resolve held by the judge: N (X no conflict, Y no verdict; +M tonight)`` —
    the open pairs the precision gate (kbcore.review_judge_gate) kept from being
    retired, by kind; pairs whose no-verdict is still being retried, and an
    unreachable judge, are their own clauses (neither is a hold)."""
    no_conflict = _count(counts, "auto_resolve_judge_held_open")
    no_verdict = _count(counts, "auto_resolve_judge_failed_open")
    tonight = _count(counts, "auto_resolve_judge_held") + _count(
        counts, "auto_resolve_judge_failed"
    )
    retry = _count(counts, "auto_resolve_judge_retry")
    down = _count(counts, "auto_resolve_gate_unavailable")
    parts = []
    if no_conflict or no_verdict or tonight:
        new = f"; +{tonight} tonight" if tonight else ""
        parts.append(
            f"auto-resolve held by the judge: {no_conflict + no_verdict} "
            f"({no_conflict} no conflict, {no_verdict} no verdict{new})"
        )
    if retry:
        parts.append(f"precision gate: {retry} retrying (no verdict yet)")
    if down:
        parts.append(f"precision gate: judge unreachable, {down} deferred")
    return "; ".join(parts) or None


def judged_line(counts: Mapping[str, Any]) -> str | None:
    """``judged pairs: N`` exactly as the digest always printed it (absent when the run
    carries no count), plus ``(T trimmed, V no verdict, R resting)`` when the contradiction
    step fitted oversized prompts, got replies without a verdict, or left out pairs resting
    after an earlier no-verdict (KB 55589) — those rest a week and are then asked again, so
    an R that never clears is a set of pairs worth a look."""
    judged = counts.get("contradiction_pairs_judged")
    if judged is None:
        return None
    clauses = [
        f"{n} {what}"
        for key, what in (
            ("contradiction_pairs_trimmed", "trimmed"),
            ("contradiction_pairs_no_verdict", "no verdict"),
            ("contradiction_pairs_resting", "resting"),
        )
        if (n := _count(counts, key))
    ]
    return f"judged pairs: {judged}" + (f" ({', '.join(clauses)})" if clauses else "")


def verified_line(counts: Mapping[str, Any]) -> list[str]:
    """``newly verified: 12 (google 10, local 2)`` — the promotions since the last report, by
    sign-in (kbcore.review_since). No line when there were none."""
    by = counts.get("newly_verified")
    if not isinstance(by, Mapping) or not by:
        return []
    return [f"newly verified: {sum(by.values())} ({', '.join(f'{k} {n}' for k, n in by.items())})"]
