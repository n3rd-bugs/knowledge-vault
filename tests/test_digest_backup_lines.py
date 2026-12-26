"""Backup digest facts, age thresholds, and which alerts make the push a KB ALERT."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from kbcore import notify
from kbcore.config import settings
from kbworker import digest
from kbworker.digest import digest_lines
from kbworker.digest_backup_lines import backup_alert_lines, backup_fact_lines

NOW = datetime(2026, 12, 20, 8, tzinfo=UTC)  # a Sunday, the default weekly report day
PKT = timezone(timedelta(hours=5))


def stamp(**kwargs):
    return (NOW - timedelta(**kwargs)).isoformat()


def record():
    return {
        "backup": {
            "ended_at": stamp(hours=1),
            "last_dump_at": stamp(hours=1),
            "dump_bytes": 1_900_000_000,
            "settings": {"state": "ok"},
            "archive": {"state": "ok"},
            "offsite": {"state": "ok"},
            "offsite_enabled": True,
            "last_offsite_at": stamp(days=1),
            "destination": {
                "remote": "gdrive:kb-backups",
                "account": "owner@example.com",
                "fingerprint": "age1old",
            },
        },
        "restore_drill": {"time": stamp(days=10), "result": "pass", "mode": "local"},
    }


def test_fact_and_integration():
    counts = record()
    assert backup_fact_lines(counts, NOW, PKT) == [
        "backup: dump 1.9 GB 12:00, settings ok, archive ok, "
        "offsite ok (gdrive:kb-backups), drill 2026-12-10 pass"
    ], "the owner's clock, not UTC"
    assert backup_fact_lines(counts)[0] in digest_lines(counts)
    assert backup_alert_lines(counts, NOW) == []


def test_ages_settings_and_missing():
    counts = record()
    backup = counts["backup"]
    backup.update(
        last_dump_at=stamp(hours=31), last_offsite_at=stamp(days=4), settings={"state": "skipped"}
    )
    counts["restore_drill"]["time"] = stamp(days=36)
    lines = backup_alert_lines(counts, NOW)
    assert len(lines) == 4 and all(line.startswith("ALERT:") for line in lines)
    backup["settings"] = {"state": "failed"}
    assert "ALERT: backup settings failed" in backup_alert_lines(counts, NOW)
    backup.update(
        last_dump_at=stamp(hours=30), last_offsite_at=stamp(days=3), settings={"state": "ok"}
    )
    counts["restore_drill"]["time"] = stamp(days=35)
    assert backup_alert_lines(counts, NOW) == []
    counts["restore_drill"]["result"] = "failed"
    assert "ALERT: restore drill failed" in backup_alert_lines(counts, NOW)
    assert backup_alert_lines({"backup": {"missing": True}}, NOW) == ["ALERT: no backup record"]


def test_offsite_disabled_and_never_pushed():
    counts = record()
    backup = counts["backup"]
    backup.update(last_offsite_at=None, offsite_enabled_at=stamp(days=4))
    assert "ALERT: no successful offsite push in 3d" in backup_alert_lines(counts, NOW)
    backup.update(offsite_enabled=False, offsite_proven_at=stamp(days=20))
    assert backup_alert_lines(counts, NOW) == []
    assert "offsite disabled" in backup_fact_lines(counts)[0]
    assert "offsite path last proven 2026-11-30" in backup_fact_lines(counts)[0]


def test_destination_change_is_shown_for_three_days():
    """It stood in one push only, so a push that got lost was the last anybody heard of it."""
    counts = record()
    backup = counts["backup"]
    backup["dest_previous"] = {
        "remote": "acme:old",
        "account": "old@example.com",
        "fingerprint": "age1different",
    }
    backup["dest_changed_at"] = stamp(hours=2)
    lines = backup_alert_lines(counts, NOW)
    assert len(lines) == 1
    assert "remote acme:old -> gdrive:kb-backups" in lines[0]
    assert "account old@example.com -> owner@example.com" in lines[0]
    assert "fingerprint age1different -> age1old" in lines[0]
    backup["dest_changed_at"] = stamp(days=3)
    assert len(backup_alert_lines(counts, NOW)) == 1
    backup["dest_changed_at"] = stamp(days=3, minutes=1)
    assert backup_alert_lines(counts, NOW) == []
    assert all(line.isascii() for line in lines + backup_fact_lines(counts))


def test_bad_records_are_ignored():
    for value in (None, [], {}, {"ended_at": "bad"}, {"time": "bad", "result": "failed"}):
        counts = {"backup": value, "restore_drill": value}
        assert backup_alert_lines(counts, NOW) == []
        assert backup_fact_lines(counts) == []


def test_an_old_copy_result_shows_its_date():
    """A backup that skips the push keeps the last result; an old one must not look new."""
    counts = record()
    counts["backup"]["offsite"] = {"state": "ok", "at": stamp(hours=9)}
    counts["backup"]["archive"] = {"state": "ok", "at": stamp(days=2, hours=2)}
    line = backup_fact_lines(counts, NOW, PKT)[0]
    assert "archive ok on 2026-12-18, offsite ok (gdrive:kb-backups), drill" in line


def test_a_whole_record_from_yesterday_shows_the_dates():
    """The 00:30 backup did not run: the age counts from now, not from the last record."""
    counts = record()
    counts["backup"]["ended_at"] = stamp(hours=22)
    counts["backup"]["offsite"] = {"state": "ok", "at": stamp(hours=29)}
    counts["backup"]["archive"] = {"state": "ok", "at": stamp(hours=29)}
    line = backup_fact_lines(counts, NOW, PKT)[0]
    assert "archive ok on 2026-12-19, offsite ok (gdrive:kb-backups) on 2026-12-19" in line


def test_the_line_shows_when_the_dump_was_made_not_when_the_upload_ended():
    counts = record()
    counts["backup"].update(last_dump_at=stamp(hours=12, minutes=30), ended_at=stamp(hours=9))
    assert backup_fact_lines(counts, NOW, PKT)[0].startswith("backup: dump 1.9 GB 00:30, ")
    # last night's run died, so the newest dump is from yesterday: 23:00 alone reads like today's
    counts["backup"]["last_dump_at"] = stamp(hours=14)
    assert "dump 1.9 GB 2026-12-19 23:00, " in backup_fact_lines(counts, NOW, PKT)[0]


def test_dates_are_the_owners_too():
    """The drill at 04:30 on the 1st is still the day before in UTC."""
    counts = record()
    counts["restore_drill"]["time"] = "2026-11-30T23:30:00+00:00"
    assert "drill 2026-12-01 pass" in backup_fact_lines(counts, NOW, PKT)[0]


def test_a_drill_that_never_ran_is_named_every_day_and_alerts_once_a_week(monkeypatch):
    counts = record()
    counts["restore_drill"] = {"missing": True}
    assert backup_fact_lines(counts, NOW)[0].endswith(", drill: no record")
    old = record()
    old["restore_drill"]["time"] = stamp(days=36)
    for day, due in (("sun", True), ("mon", False), ("sometimes", False)):
        monkeypatch.setattr(settings, "kb_weekly_day", day)
        never = ["ALERT: no restore drill on record"] if due else []
        late = ["ALERT: restore drill older than 35d"] if due else []
        for unpaged in (False, True):
            assert backup_alert_lines(counts, NOW, unpaged=unpaged) == never, day
            assert backup_alert_lines(old, NOW, unpaged=unpaged) == late, day


@pytest.mark.parametrize(
    ("started", "due"),
    [("2026-12-19T00:45:00+05:00", True), ("2026-12-21T11:00:00+00:00", False)],
)
def test_a_weekend_pass_that_ends_on_monday_brings_the_weekly_drill_alert(started, due):
    """At the weekend the pass has no time limit. One from Saturday to Monday sends no push on
    Sunday, so while the queue was long the alert never came."""
    counts = record() | {"run_started_at": started}
    counts["restore_drill"] = {"missing": True}
    monday = datetime(2026, 12, 21, 12, tzinfo=UTC)
    want = ["ALERT: no restore drill on record"] if due else []
    assert backup_alert_lines(counts, monday) == want


FAILED = {"result": "failed", "ended_at": stamp(hours=8)}  # the 00:30 run: its unit paged
LOST = {"suspect": "items 5 -> 3", "last_dump_at": stamp(hours=40)}
NO_PUSH = {"last_offsite_at": stamp(days=4)}


@pytest.mark.parametrize(
    ("backup", "lines", "alarm"),
    [
        ({}, 0, False),
        # nothing else says these
        ({"last_dump_at": stamp(hours=40)}, 1, True),
        ({"settings": {"state": "partial"}}, 1, True),
        ({"settings": {"state": "failed"}} | FAILED, 2, True),
        (NO_PUSH | {"offsite": {"state": "skipped"}}, 1, True),
        # a failed unit has said these at night
        (FAILED, 1, False),
        (FAILED | LOST, 2, False),
        (FAILED | NO_PUSH | {"offsite": {"state": "failed", "at": stamp(hours=8)}}, 2, False),
        # the push failed at 00:30; the run after the pass was fine and kept that result
        (NO_PUSH | {"offsite": {"state": "failed", "at": stamp(hours=20)}}, 1, False),
        # it failed once, days ago, and nothing has run since: nobody pages any more
        (FAILED | {"ended_at": stamp(hours=31)}, 1, True),
        (FAILED | LOST | {"ended_at": stamp(days=3)}, 2, True),
        (NO_PUSH | {"offsite": {"state": "failed", "at": stamp(days=4)}}, 1, True),
    ],
)
def test_a_backup_alert_makes_the_push_a_kb_alert_unless_a_unit_has_paged(
    monkeypatch, backup, lines, alarm
):
    counts = record()
    counts["backup"].update(backup)
    found = backup_alert_lines(counts, NOW)
    assert len(found) == lines and all(line.startswith("ALERT:") for line in found)
    assert bool(backup_alert_lines(counts, NOW, unpaged=True)) is alarm

    class Morning(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr("kbworker.digest_backup_lines.datetime", Morning)
    monkeypatch.setattr(notify, "push_digest", lambda ls, **kw: calls.append((ls, kw)) or True)
    assert digest.push_run_digest({"cohort_jobs_read": 1, **counts}) is True
    ((sent, how),) = calls
    if alarm:
        assert sent[: len(found)] == found
    else:
        assert sent == ["1 piece read.", *(ln.replace("ALERT: ", "Needs you: ") for ln in found)]
    assert how.pop("page") == "/status"
    assert how == (
        {"title": "KB ALERT", "priority": "high"} if alarm else {"title": "KB: the night was good"}
    )


def test_a_failed_drill_has_paged_already():
    counts = record()
    counts["restore_drill"].update(result="failed", time=stamp(days=2))
    assert backup_alert_lines(counts, NOW) == ["ALERT: restore drill failed"]
    assert backup_alert_lines(counts, NOW, unpaged=True) == []


@pytest.mark.parametrize(
    "why",
    [
        "items 120000 -> 90000, chunks 7 -> 6",
        # a disk set back to an older state: a cut inside the last number names a false loss
        "items 1183420 -> 1170010, chunks 7021130 -> 6998700, relations 3012200 -> 3001010, "
        "raw_files 412300 -> 410020",
    ],
)
def test_a_suspect_backup_says_what_was_lost(why):
    counts = record()
    counts["backup"].update(FAILED, suspect=why)
    assert backup_alert_lines(counts, NOW) == [f"ALERT: suspect backup, kept aside: {why}"]
