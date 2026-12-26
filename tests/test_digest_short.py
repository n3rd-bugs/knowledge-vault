"""What reaches the phone on a good night, and what stays in the report."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from kbcore import fleet_stale, notify
from kbcore.config import settings
from kbcore.ingest import ingest
from kbworker import digest, digest_fleet_lines
from kbworker.digest_short import short_lines, short_title

PAUSE = {"stopped": {"queued_drained": {"reason": "battery", "deferred": 0}}}
POWER = "The power went off, so the pass stopped. It goes on by itself when the power is back."
PAIRS = [[101, 99], [205, 203]]
OLD = "v1 (update by hand once)"
HOOKS = "Needs you: old hooks on dev10 (update by hand once). There: bash ~/.claude/hooks/update.sh"
SILENT = "Needs you: nothing came from rm1 for 4 days. Is it on?"
RED = "the search test is still red, see /review."


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(
        notify, "push_until_sent", lambda lines, **how: calls.append((lines, how)) or True
    )
    return calls


def test_the_owners_example(sent, caplog):
    counts = {
        "cohort_jobs_read": 310,
        "cohort_jobs": 315,
        "queued_items_saved": 489,
        "capacity": {"backlog_windows": 780, "backlog_drain_h": 29.8},
        "auto_apply_counts": {"triage_unresolvable": 2},
        "eval_case_ranks": {"a private question": 1},
    }
    with caplog.at_level(logging.INFO, logger=digest.logger.name):
        assert digest.push_run_digest(counts)
    ((lines, how),) = sent
    assert how == {"page": "/status", "title": "KB: the night was good"}
    assert lines == [
        "310 pieces read, 489 new notes.",
        "780 pieces wait, about 30 hours of reading.",
        "Needs you: 2 notes that only you can settle.",
    ]
    assert caplog.messages.count(f"lines not pushed: {digest.digest_lines(counts)}") == 1
    assert "private question" not in caplog.text


@pytest.mark.parametrize(
    ("counts", "title"),
    [
        ({"run_secs": 71999}, "the night was good"),
        ({"run_secs": 72000}, "the weekend was good"),
        ({"stopped": {"drain": {"reason": "deadline"}}}, "the night was good"),
        (PAUSE | {"run_secs": 90000}, "the night was cut short"),
    ],
)
def test_the_title(counts, title):
    assert short_title(counts) == "KB: " + title


def test_five_lines_of_news_and_the_pause_comes_first():
    counts = {
        "cohort_jobs": 1200,
        "queued_items_saved": 3199,
        "capacity": {"backlog_windows": 2000},
        "newly_verified": {"google": 10, "local": 2},
        "archived": 120,
        "auto_resolved_pairs": PAIRS,
    }
    lines = [
        "1,200 pieces read, 3,199 new notes.",
        "2,000 pieces wait.",
        "12 notes confirmed (google 10, local 2).",
        "120 unused notes archived. kb archive --undo ID brings one back.",
        "The KB settled 2 contradictions itself (kept 101 over 99, 205 over 203).",
    ]
    assert short_lines(counts) == lines
    assert short_lines(counts | PAUSE) == [POWER, *lines[:4]]


def test_singulars():
    assert short_lines(
        {
            "cohort_jobs_read": 1,
            "queued_items_saved": 1,
            "capacity": {"backlog_windows": 1, "backlog_drain_h": 1.2},
            "newly_verified": {"local": 1},
            "archived": 1,
            "auto_resolved_pairs": [[101, 99]],
            "auto_apply_counts": {"triage_unresolvable": 1},
            "unverified_replacements": [[99, 101]],
        }
    ) == [
        "1 piece read, 1 new note.",
        "1 piece waits, about 1 hour of reading.",
        "1 note confirmed (local 1).",
        "1 unused note archived. kb archive --undo ID brings one back.",
        "The KB settled 1 contradiction itself (kept 101 over 99).",
        "Needs you: 1 note that only you can settle.",
        "Needs you: 1 confirmed note was replaced by an unconfirmed one (99 -> 101).",
    ]


def test_all_is_read():
    counts = {"cohort_jobs_read": 9, "capacity": {"backlog_windows": 0, "backlog_counted": True}}
    assert short_lines(counts) == ["9 pieces read.", "Nothing waits any more."]
    counts["capacity"]["backlog_counted"] = False
    assert short_lines(counts) == ["9 pieces read."], "an estimate of nothing proves nothing"


def test_nothing_read():
    empty = {"backlog_windows": 0, "backlog_counted": True}
    none = {"cohort_jobs_read": 0, "cohort_jobs": 3, "capacity": empty}
    assert short_lines(none) == ["Nothing new to read."]
    assert short_lines(none | PAUSE) == [POWER]
    assert short_lines(none | {"capacity": {"backlog_windows": 2, "backlog_drain_h": 0.7}}) == [
        "Nothing was read this time.",
        "2 pieces wait, less than an hour of reading.",
    ]


@pytest.mark.parametrize(
    ("cause", "line"),
    [
        ({"auto_apply_counts": {"triage_unresolvable": 2}}, "2 notes that only you can settle."),
        (
            {"auto_resolve_held": 1, "auto_resolve_held_open": 9},
            "1 new pair of conflicting notes (9 in all), see /review.",
        ),
        (
            {"auto_resolve_held": 1, "auto_resolve_verified_held": 2, "auto_resolve_held_open": 9},
            "3 new pairs of conflicting notes (11 in all), see /review.",
        ),
        (
            {"unverified_replacements": [[99, 101], [203, 205]]},
            "2 confirmed notes were replaced by unconfirmed ones (99 -> 101, 203 -> 205).",
        ),
        (
            {
                "attempts_cap_retirements": 4,
                "attempts_cap_names": {"attempts_cap_retirements": ["a", "b", "c", "d"]},
            },
            "the KB gave up on 4 sessions after several tries: a, b, c, ...",
        ),
        (
            {
                "attempts_cap_rows_retired": 1,
                "attempts_cap_names": {"attempts_cap_rows_retired": ["acme"]},
            },
            "the KB gave up on 1 part of a session after several tries: acme",
        ),
        ({"deferral_escalations": 2}, "the KB gave up on 2 pieces of text after several tries."),
        ({"disk_pct": 80}, "disk 80% full - free space before writes fail"),
        (
            {"recall_top": {"id": 4, "lines": 12, "total": 200}},
            "note 4 is 6% of all that sessions are shown unasked. Does it help them? kb get 4",
        ),
        (
            {"ingest_queue_pending": 80},
            "the queue is nearly full. When it is full, new text is refused.",
        ),
        ({"swap_used_pct": 71}, "the server is short of memory (71% of swap used)."),
        (
            {
                "eval_regression": True,
                "eval_regression_cause": ["persistent"],
                "eval_persistence_repeat": True,
            },
            RED,
        ),
        ({"eval_regression_open": {"review": 42}}, RED),
        (
            {"eval_epoch_reset": {"queries": 42}},
            "new search test set. Set the floors again (eval/EPOCHS.md).",
        ),
        (
            {"fleet_stale_hooks": {"unsigned": True, "server": "v1"}},
            "the new session hooks are not signed, so no machine gets them: make deploy",
        ),
    ],
)
def test_only_what_needs_the_owner(monkeypatch, cause, line):
    monkeypatch.setattr(settings, "kb_disk_alert_pct", 80)
    monkeypatch.setattr(digest_fleet_lines, "MAX_PENDING", 100)
    quiet = {
        "disk_pct": 79,
        "swap_used_pct": 70,
        "ingest_queue_pending": 79,
        "auto_resolve_held_open": 9,
        "auto_resolve_verified_held_open": 0,
        "recall_top": {"lines": 10, "total": 200},
        "eval_rerank_tally": {"fallback": 2},
        "eval_trust_status": "watch",
        "untriaged_expiring_7d": 1,
        "queued_drained": 4,
        "resend_summary": {"refused_rows": 2000},
        "capacity": {"model_s": 50},
        "newly_verified": {"google": 0},
        "archived": 0,
        "search_misses_24h": 3,
    }
    assert short_lines(quiet) == []
    assert short_lines(quiet | cause) == ["Needs you: " + line]


def test_backup_drive_and_the_weekly_request_for_the_key(monkeypatch):
    now = datetime.now(UTC)
    monkeypatch.setattr(settings, "kb_weekly_day", now.astimezone().strftime("%a").lower())
    monkeypatch.setattr(settings, "kb_offsite_proof_days", 90)
    monkeypatch.setattr(settings, "kb_drive_alert_weeks", 4)
    backup = {
        "ended_at": now.isoformat(),
        "result": "failed",
        "offsite_enabled": True,
        "drive": {"at": now.isoformat(), "free": 2**30, "weeks": 2},
    }
    assert short_lines({"backup": backup}) == [
        "Needs you: the last backup run failed",
        "Needs you: Drive is full in about 2 weeks, 1.0 GB free",
        "Needs you: offsite copy: never opened, bring the key: scripts/offsite_proof.sh",
    ]
    backup.update(result="ok", drive=None, offsite_proven_at=now.isoformat())
    assert short_lines({"backup": backup}) == []


def test_only_three_resends_and_no_command():
    entries = [{"principal": "acme@dev", "sid8": f"abc{i}", "mb": 5.3, "rows": 4} for i in range(5)]
    assert short_lines({"resend_summary": {"overlap_alerts": entries}}) == [
        f"Needs you: acme@dev (session abc{i}) sent 5.3 MB a second time. "
        "The nightly report has the repair."
        for i in range(3)
    ]


def test_the_limits_on_pairs_and_owner_lines():
    counts = {
        "auto_resolved_pairs": PAIRS * 4,
        "fleet_silent": [{"host": f"pc{i}"} for i in range(11)],
    }
    news, *needs = short_lines(counts)
    assert news.count(" over ") == 5 and "+3 more" in news
    assert len(needs) == 9 and all(ln.startswith("Needs you: ") for ln in needs)
    assert needs[-1] == "Needs you: 3 more, see the nightly report."


FLEET = {
    "fleet_stale_hooks": {
        "boxes": {"acme@dev10/home": OLD, "pumps@dev10": OLD, "acme@auto": "v1 (updates itself)"}
    },
    "fleet_silent": [{"host": "rm1", "age_hours": 96}],
}


def test_only_hosts_new_to_their_list():
    assert short_lines(FLEET) == [HOOKS, SILENT]
    before = {
        "fleet_stale_hooks": {"boxes": {"other@dev10": OLD}},
        "fleet_silent": [{"host": "rm1"}],
    }
    assert short_lines(FLEET | {"last_report": before}) == []
    before = {
        "fleet_stale_hooks": {"boxes": {"other@rm1": OLD}},
        "fleet_silent": [{"host": "dev10"}],
    }
    assert short_lines(FLEET | {"last_report": before}) == [HOOKS, SILENT]


def test_only_the_nightly_report_before_this_one_counts(kb, sent):
    def report(number, **meta):
        return ingest(
            "kb-system",
            "report",
            f"Report {number}",
            f"Run {number}",
            kind="chat",
            uri=f"report:test-{number}",
            meta=meta,
        )

    report(1, consolidation=True, **FLEET)
    report(2, consolidation=True, fleet_silent=FLEET["fleet_silent"])
    report(3, weekly_report=True)
    current = report(4, consolidation=True, **FLEET)
    report(5, consolidation=True)
    assert digest.push_run_digest(FLEET | {"report_item_id": current})
    assert sent[0][0] == [HOOKS]


@pytest.mark.parametrize(
    ("before", "asks"),
    [({}, True), ({"eval_floor_mrr": 0.9}, True), ({"eval_floor_mrr": 0.86}, False)],
    ids=["unknown", "as before", "set again"],
)
def test_the_floors_are_asked_for_until_they_are_set_again(kb, sent, before, asks):
    """They were changed together with the test set, and the push asked for it all the same."""
    ids = [
        ingest(
            "kb-system",
            "report",
            f"Report {n}",
            f"Run {n}",
            kind="chat",
            uri=f"report:test-{n}",
            meta={"consolidation": True} | floors,
        )
        for n, floors in enumerate((before, {"eval_floor_mrr": 0.9}))
    ]
    counts = {"eval_epoch_reset": {"queries": 79}, "eval_floor_mrr": 0.9, "cohort_jobs_read": 1}
    assert digest.push_run_digest(counts | {"report_item_id": ids[1]})
    line = "Needs you: new search test set. Set the floors again (eval/EPOCHS.md)."
    assert sent[0][0] == ["1 piece read."] + [line] * asks


def test_the_machines_are_news_when_the_read_fails(monkeypatch, sent):
    def down(report_id):
        raise RuntimeError("no report")

    monkeypatch.setattr(fleet_stale, "last_report", down)
    assert digest.push_run_digest(FLEET | {"report_item_id": 10, "last_report": FLEET})
    assert sent[0][0] == [HOOKS, SILENT]


@pytest.mark.parametrize(
    "alarm",
    [
        {"steps_failed": ["queued_drained"]},
        {"eval_regression": True},
        {"ingest_queue_pending": 100},
        {"backup": {"missing": True}},
    ],
)
def test_an_alarm_keeps_the_full_digest(monkeypatch, sent, alarm):
    monkeypatch.setattr(digest_fleet_lines, "MAX_PENDING", 100)
    counts = (
        FLEET
        | alarm
        | {
            "last_report": FLEET,
            "queued_drained": 2,
            "queued_items_saved": 4,
            "eval_regression_open": {"review": 2},
            "eval_case_persistent": [{"case": i} for i in range(8)],
            "eval_case_first_pass": [{"case": i} for i in range(8)],
            "review_triaged": 1,
            "review_expired": 5,
            "archived": 1,
            "swap_used_pct": 78,
            "newly_verified": {"local": 1},
        }
    )
    expected = digest.digest_lines(counts)
    assert len(expected) == 20 and any("FLEET SILENT" in ln for ln in expected)
    assert digest.push_run_digest(counts)
    assert sent == [(expected, {"page": "/status", "title": "KB ALERT", "priority": "high"})]


@pytest.mark.parametrize("odd", [None, "some", [None, "x"], {"key": []}])
def test_an_odd_count_cannot_cost_the_message(odd):
    counts = dict.fromkeys(
        (
            "capacity",
            "cohort_jobs_read",
            "stopped",
            "newly_verified",
            "archived",
            "recall_top",
            "auto_resolved_pairs",
            "unverified_replacements",
            "auto_apply_counts",
            "attempts_cap_names",
            "fleet_stale_hooks",
            "fleet_silent",
            "last_report",
            "resend_summary",
            "run_secs",
            "backup",
            "restore_drill",
            "eval_epoch_reset",
            "ingest_queue_pending",
            "swap_used_pct",
        ),
        odd,
    )
    counts.update(attempts_cap_retirements=1, deferral_escalations=2)
    assert short_title(counts) == "KB: the night was good"
    assert len(short_lines(counts)) >= 2


def test_names_cannot_add_lines_or_non_ascii_text():
    counts = {
        "newly_verified": {"gas\né": 1},
        "fleet_silent": [{"host": "tête\n2"}],
        "recall_top": {"lines": "many", "total": 300},
        "fleet_stale_hooks": {"boxes": {"acme@café": "old (à la main)"}},
        "resend_summary": {"overlap_alerts": [{"sid8": "ä", "principal": "é", "mb": 1, "rows": 2}]},
    }
    lines = short_lines(counts)
    assert len(lines) == 4 and all(ln.isascii() and "\n" not in ln for ln in lines)
