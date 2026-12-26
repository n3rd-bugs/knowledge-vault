"""The morning message when the night raised no alarm."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from math import isfinite
from typing import Any

from kbcore.fleet_rows import host_of
from kbworker import digest_fleet_lines as fleet
from kbworker.digest import SWAP_ALERT_PCT, _capped_names
from kbworker.digest_backup_lines import _proof_line, _safe, backup_alert_lines
from kbworker.digest_drive_lines import drive_alert_lines
from kbworker.digest_health_lines import disk_lines, recall_lines
from kbworker.digest_lines import battery_paused
from kbworker.digest_recency_lines import _count, _named
from kbworker.digest_resend_alert import resend_alert_lines
from kbworker.eval_epoch_lines import eval_epoch_line

Counts = Mapping[str, Any]


def _mapping(value: Any) -> Counts:
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _number(value: Any) -> bool:
    return fleet.is_num(value) and isfinite(value) and value >= 0


def _many(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _pairs(value: Any) -> list[list[int]]:
    return [
        p
        for p in _list(value)
        if isinstance(p, list) and len(p) == 2 and all(type(i) is int for i in p)
    ]


def short_title(counts: Counts) -> str:
    counts = _mapping(counts)
    if battery_paused(counts):
        return "KB: the night was cut short"
    seconds = counts.get("run_secs")
    if _number(seconds) and seconds >= 20 * 3600:
        return "KB: the weekend was good"
    return "KB: the night was good"


def _news(counts: Counts) -> list[str]:
    lines = []
    paused = battery_paused(counts)
    if paused:
        lines.append(
            "The power went off, so the pass stopped. It goes on by itself when the power is back."
        )
    cap = _mapping(counts.get("capacity"))
    waiting = _count(cap, "backlog_windows")
    read = counts.get("cohort_jobs_read", counts.get("cohort_jobs"))
    saved = counts.get("queued_items_saved")
    read_some = type(read) is int and read > 0
    if read_some:
        notes = f", {_many(saved, 'new note')}" if type(saved) is int and saved >= 0 else ""
        lines.append(f"{_many(read, 'piece')} read{notes}.")
    elif type(read) is int and read == 0 and not paused:
        pending = waiting or _count(cap, "pending_rows") or _count(counts, "ingest_queue_pending")
        lines.append("Nothing was read this time." if pending else "Nothing new to read.")
    if waiting:
        line = _many(waiting, "piece") + (" waits" if waiting == 1 else " wait")
        hours = cap.get("backlog_drain_h")
        if _number(hours):
            how_long = "less than an hour" if hours < 1 else f"about {_many(round(hours), 'hour')}"
            line += f", {how_long} of reading"
        lines.append(line + ".")
    elif read_some and cap.get("backlog_counted") and cap.get("backlog_windows") == 0:
        lines.append("Nothing waits any more.")
    by = _mapping(counts.get("newly_verified"))
    verified = {k: _count(by, k) for k in by if isinstance(k, str) and _count(by, k)}
    if verified:
        who = ", ".join(f"{_safe(k)} {n:,}" for k, n in verified.items())
        lines.append(f"{_many(sum(verified.values()), 'note')} confirmed ({who}).")
    if archived := _count(counts, "archived"):
        lines.append(
            f"{_many(archived, 'unused note')} archived. kb archive --undo ID brings one back."
        )
    if pairs := _pairs(counts.get("auto_resolved_pairs")):
        lines.append(
            f"The KB settled {_many(len(pairs), 'contradiction')} itself "
            f"(kept {_named(pairs, 'over')})."
        )
    return lines[:5]


def _review(counts: Counts) -> list[str]:
    lines = []
    if stuck := _count(_mapping(counts.get("auto_apply_counts")), "triage_unresolvable"):
        lines.append(f"{_many(stuck, 'note')} that only you can settle.")
    keys = ("auto_resolve_held", "auto_resolve_verified_held")
    if new := sum(_count(counts, k) for k in keys):
        total = sum(max(_count(counts, k), _count(counts, k + "_open")) for k in keys)
        pairs_of = f"{_many(new, 'new pair')} of conflicting notes"
        lines.append(f"{pairs_of} ({total:,} in all), see /review.")
    if pairs := _pairs(counts.get("unverified_replacements")):
        verb = (
            "was replaced by an unconfirmed one"
            if len(pairs) == 1
            else "were replaced by unconfirmed ones"
        )
        lines.append(f"{_many(len(pairs), 'confirmed note')} {verb} ({_named(pairs, '->')}).")
    for key, unit, rest in (
        ("attempts_cap_retirements", "session", ""),
        ("attempts_cap_rows_retired", "part", " of a session"),
        ("deferral_escalations", "piece", " of text"),
    ):
        if n := _count(counts, key):
            names = _capped_names(counts, key) or "."
            lines.append(f"the KB gave up on {_many(n, unit)}{rest} after several tries{names}")
    return lines


def _old_hooks(counts: Counts) -> dict[str, str]:
    boxes = _mapping(_mapping(counts.get("fleet_stale_hooks")).get("boxes"))
    hosts = {}
    for name, verdict in boxes.items():
        if isinstance(name, str) and isinstance(verdict, str):
            host = host_of(name.partition("/")[0])
            status = verdict.partition("(")[2].removesuffix(")") or "update status unknown"
            if host not in hosts or status != "updates itself":
                hosts[host] = status
    return hosts


def _silent(counts: Counts) -> dict[str, Any]:
    return {
        host: entry.get("age_hours")
        for entry in _list(counts.get("fleet_silent"))
        if (host := fleet.silent_host(entry))
    }


def _machines(counts: Counts) -> list[str]:
    previous = _mapping(counts.get("last_report"))
    old, silent = _old_hooks(previous), _silent(previous)
    lines = []
    for host, status in _old_hooks(counts).items():
        if host not in old and status != "updates itself":
            lines.append(
                f"old hooks on {_safe(host)} ({_safe(status)}). "
                "There: bash ~/.claude/hooks/update.sh"
            )
    for host, age in _silent(counts).items():
        if host not in silent:
            since = ""
            if _number(age):
                duration = _many(int(age // 24), "day") if age >= 24 else fleet.age_label(age)
                since = f" for {duration}"
            lines.append(f"nothing came from {_safe(host)}{since}. Is it on?")
    return lines


def _floors_set_again(counts: Counts) -> bool:
    before = _mapping(counts.get("last_report"))
    floors = ("eval_floor_hit_at_5", "eval_floor_mrr")
    return any(before.get(key) not in (None, counts.get(key)) for key in floors)


def short_lines(counts: Counts) -> list[str]:
    counts = _mapping(counts)
    needs = _review(counts)
    needs += backup_alert_lines(counts) + disk_lines(counts) + drive_alert_lines(counts)
    if recall_lines(counts):
        top = counts["recall_top"]
        share = f"{top['lines'] / top['total']:.0%}"
        needs.append(
            f"note {top.get('id')} is {share} of all that sessions are shown unasked. "
            f"Does it help them? kb get {top.get('id')}"
        )
    needs += _proof_line(counts, datetime.now(UTC), None)
    pending = counts.get("ingest_queue_pending")
    if _number(pending) and fleet.queue_depth_line(pending):
        needs.append("the queue is nearly full. When it is full, new text is refused.")
    swap = counts.get("swap_used_pct")
    if _number(swap) and swap > SWAP_ALERT_PCT:
        needs.append(f"the server is short of memory ({swap:.0f}% of swap used).")
    if counts.get("eval_regression") or counts.get("eval_regression_open"):
        needs.append("the search test is still red, see /review.")
    if eval_epoch_line(counts) and not _floors_set_again(counts):
        needs.append("new search test set. Set the floors again (eval/EPOCHS.md).")
    if fleet.unsigned_hooks_line(counts.get("fleet_stale_hooks")):
        needs.append("the new session hooks are not signed, so no machine gets them: make deploy")
    needs += resend_alert_lines(counts.get("resend_summary"), short=True) + _machines(counts)
    if len(needs) > 8:
        needs[8:] = [f"{len(needs) - 8:,} more, see the nightly report."]
    return _news(counts) + [
        f"Needs you: {_safe(line.removeprefix('ALERT: '), 500)}" for line in needs
    ]
