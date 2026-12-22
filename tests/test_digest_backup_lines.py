"""Backup digest facts, age thresholds and destination-change deduplication."""

from datetime import UTC, datetime, timedelta

from kbworker.digest import digest_lines
from kbworker.digest_backup_lines import backup_alert_lines, backup_fact_lines

NOW = datetime(2026, 12, 20, 8, tzinfo=UTC)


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
        "backup_previous": {},
    }


def test_fact_and_integration():
    counts = record()
    assert backup_fact_lines(counts) == [
        "backup: dump 1.9 GB 07:00, settings ok, archive ok, "
        "offsite ok (gdrive:kb-backups), drill 2026-12-10 pass"
    ]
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


def test_destination_change_once():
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
    counts["backup_previous"] = {"dest_changed_at": backup["dest_changed_at"]}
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
    line = backup_fact_lines(counts, NOW)[0]
    assert "archive ok on 2026-12-18, offsite ok (gdrive:kb-backups), drill" in line


def test_a_whole_record_from_yesterday_shows_the_dates():
    """The 00:30 backup did not run: the age counts from now, not from the last record."""
    counts = record()
    counts["backup"]["ended_at"] = stamp(hours=22)
    counts["backup"]["offsite"] = {"state": "ok", "at": stamp(hours=29)}
    counts["backup"]["archive"] = {"state": "ok", "at": stamp(hours=29)}
    line = backup_fact_lines(counts, NOW)[0]
    assert "archive ok on 2026-12-19, offsite ok (gdrive:kb-backups) on 2026-12-19" in line
