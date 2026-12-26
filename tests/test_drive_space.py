"""How much room Google Drive has left: read by the backup, shown in the weekly push, and an alert
before it runs out (offsite.sh space, backup_status.py, kbworker.digest_drive_lines).

backup.sh runs as in test_backup_archive.py; rclone is a stand-in that writes down each call.
"""

from __future__ import annotations

import importlib.util
import json
import random
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from kbcore import db, notify
from kbcore.config import settings
from kbworker import digest, run_report, weekly, weekly_render
from kbworker.digest_drive_lines import drive_alert_lines, drive_line
from tests.test_backup_archive import BACKUP, POST_PASS, REPO, _rig, _run, _status, _stub
from tests.test_fleet_flush import MISS_STATS, WEEK
from tests.test_offsite_backup import _run_offsite, _write_stub

_SPEC = importlib.util.spec_from_file_location(
    "backup_status", REPO / "scripts" / "backup_status.py"
)
backup_status = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backup_status)

GB = 2**30
ABOUT = {"total": 200 * GB, "used": 40 * GB, "trashed": 8 * GB, "other": 60 * GB, "free": 100 * GB}

RCLONE = r"""echo "$*" >> "$STUB_LOG"
case "$1" in
  copy) [ -z "${STUB_NO_ROOM-}" ] || { echo "quota exceeded" >&2; exit 1; }; cp "$2" "$REMOTE/" ;;
  lsf) ls "$REMOTE" ;;
  about) eval "$STUB_ABOUT" ;;
  *) echo "unexpected: $*" >&2; exit 9 ;;
esac"""


@pytest.fixture
def server(tmp_path):
    """A server with offsite copies. ``night(...)`` is one run of backup.sh."""
    (tmp_path / "remote").mkdir()
    (tmp_path / "about.json").write_text(json.dumps(ABOUT, indent="\t"))
    extra = f"KB_AGE_RECIPIENT=age1{'q' * 58}\nKB_RCLONE_REMOTE=acme:copies\nKB_OFFSITE_KEEP=2\n"
    rig = _rig(tmp_path, offsite=True, extra_env=extra)
    _stub(tmp_path / "bin", "rclone", RCLONE)
    _stub(tmp_path / "bin", "age", 'cp "${@: -1}" "$4"')
    rig["env"] |= {
        "STUB_LOG": str(tmp_path / "rclone.log"),
        "REMOTE": str(tmp_path / "remote"),
        "STUB_ABOUT": f'cat "{tmp_path / "about.json"}"',
    }
    rig["settings"] = rig["envfile"].read_text()
    rig["root"] = tmp_path

    def night(*args: str, weeks: str = "KB_DRIVE_ALERT_WEEKS=4\n", **env: str):
        rig["envfile"].write_text(rig["settings"] + weeks)
        (tmp_path / "rclone.log").write_text("")
        done = _run(BACKUP, rig["env"] | env, *args)
        calls = (tmp_path / "rclone.log").read_text().splitlines()
        return done, [call.split()[0] for call in calls], _status(rig)[1]

    rig["night"] = night
    return rig


# --- the backup --------------------------------------------------------------------------------
def test_the_room_is_read_after_the_uploads(server):
    done, calls, status = server["night"]()
    assert done.returncode == 0, done.stderr
    assert calls == ["copy", "lsf", "copy", "lsf", "about"]
    today = datetime.now(UTC).date().isoformat()
    drive = status["drive"]
    assert drive.pop("at").startswith(today)
    assert drive == {
        **{key: ABOUT[key] for key in ("total", "used", "free", "trashed")},
        "readings": [[today, 100 * GB]],  # with the photos: all that is not free
        "weeks": None,
    }


@pytest.mark.parametrize("unset", ["", "KB_DRIVE_ALERT_WEEKS=0\n", "KB_DRIVE_ALERT_WEEKS=\n"])
def test_without_the_setting_nobody_asks_and_the_status_is_as_before(server, unset):
    server["night"]()  # a reading of the days when it was on goes away too
    done, calls, status = server["night"](weeks=unset)
    assert done.returncode == 0 and "about" not in calls
    assert set(status) == {
        "started_at", "ended_at", "mode", "result", "dump_bytes", "raw_bytes", "sidecar_ok",
        "offsite_enabled", "last_dump_at", "last_offsite_at", "destination", "offsite_enabled_at",
        "offsite_proven_at", "settings", "archive", "offsite",
    }  # fmt: skip


ABOUT_FAILS = {
    "it fails": "echo 'Failed to about: 403' >&2; exit 1",
    "it hangs": "sleep 60",
    "it is not possible there": "echo 'does not support about' >&2; exit 1",
    "it says something else": 'echo \'{"total": "much"}\'',
}


@pytest.mark.parametrize("fault", ABOUT_FAILS)
def test_a_reading_that_fails_changes_nothing_about_the_backup(server, fault):
    server["night"]()
    pushed = sorted(path.name for path in (server["root"] / "remote").iterdir())
    good, _, before = server["night"]()
    # The real limit is a minute; every other call of timeout is left alone.
    _stub(
        server["root"] / "bin",
        "timeout",
        '[ "$1 $2 $3" != "-k 5 60" ] || { > "$REMOTE/../limited"; shift 3; set -- -k 1 1 "$@"; }\n'
        'exec /usr/bin/timeout "$@"',
    )
    bad, calls, after = server["night"](STUB_ABOUT=ABOUT_FAILS[fault])
    assert calls[-1] == "about" and bad.returncode == good.returncode == 0
    assert (server["root"] / "limited").exists(), "the backup would wait for it without an end"

    def told(out: str) -> list[str]:
        return re.sub(r"\d+s\b|/\S+", "", out).splitlines()

    assert told(bad.stdout) == told(good.stdout)
    news = [line for line in told(bad.stderr) if line not in told(good.stderr)]
    assert [line for line in news if line.startswith("offsite: FAIL")] and len(news) <= 2, news
    assert sorted(path.name for path in (server["root"] / "remote").iterdir()) == pushed
    assert after["result"] == "ok" and after["offsite"]["state"] == "ok"
    assert after["drive"] == before["drive"], "the last reading stays, with its own time"


def test_a_push_that_finds_no_room_still_reads_it(server):
    done, calls, status = server["night"](STUB_NO_ROOM="1")
    assert done.returncode == 1 and status["offsite"]["state"] == "failed"
    assert calls[-1] == "about" and status["drive"]["free"] == 100 * GB


def test_an_account_over_its_limit_is_an_alert(server, four_weeks):
    """As when a paid plan ends: the limit falls below what lies there."""
    server["night"]()
    over = {**ABOUT, "total": 15 * GB, "free": -85 * GB}
    (server["root"] / "about.json").write_text(json.dumps(over))
    _, _, status = server["night"]()
    assert status["drive"]["readings"][-1][1] == 100 * GB, "what lies there has not changed"
    counts, now = {"backup": status}, datetime.now(UTC)
    said = "ALERT: Drive has no room for 3 more nights, -85.0 GB free"
    assert drive_alert_lines(counts, now) == [said]
    assert drive_line(counts, now) == ["Drive: -85 GB free of 15, 8 GB in the trash"]


def test_the_backup_after_the_pass_keeps_the_reading(server):
    _, _, night = server["night"]()
    _, calls, after = server["night"](*POST_PASS)
    assert calls == [] and after["drive"] == night["drive"]


def test_another_account_starts_with_no_history(server):
    server["night"]()
    server["settings"] += "KB_RCLONE_REMOTE=example:copies\n"
    done, _, status = server["night"](STUB_ABOUT="exit 1")
    assert done.returncode == 0 and "drive" not in status


def test_without_offsite_copies_the_old_reading_goes(server):
    server["night"]()
    server["settings"] += "KB_OFFSITE_ENABLED=false\n"
    _, calls, status = server["night"]()
    assert calls == [] and "drive" not in status


def test_a_damaged_status_file_costs_the_forecast_only(server):
    server["night"]()
    path, status = _status(server)
    status["drive"]["readings"] = [["yesterday", 1]]
    path.write_text(json.dumps(status))
    done, _, after = server["night"]()
    assert done.returncode == 0 and after["result"] == "ok"
    assert "the offsite space is unclear: ValueError" in done.stderr


def test_the_account_is_asked_with_the_configuration_of_the_server(tmp_path):
    """offsite.sh space alone: one line, and the arguments it takes."""
    (tmp_path / "bin").mkdir()
    rclone = _write_stub(
        tmp_path / "bin",
        "rclone",
        f"#!/usr/bin/env bash\necho \"$*\" >> \"$STUB_LOG\"\nprintf '%s' '{json.dumps(ABOUT)}'\n",
    )
    env = {"KB_RCLONE_BIN": str(rclone), "KB_RCLONE_REMOTE": "acme:copies"}
    done = _run_offsite(["space"], env, tmp_path)
    assert done.returncode == 0 and len(done.stdout.splitlines()) == 1
    assert json.loads(done.stdout) == ABOUT
    assert (tmp_path / "stub.log").read_text() == "about --json acme:copies\n"
    assert _run_offsite(["space", "x"], env, tmp_path).returncode == 1
    assert _run_offsite(["space"], env | {"KB_RCLONE_REMOTE": ""}, tmp_path).returncode == 1


# --- the forecast ------------------------------------------------------------------------------
DAY = date(2026, 12, 24)


def _daily(last: int, step: int, days: int = 14) -> dict[date, int]:
    """One figure a day, the newest on DAY. The steps are not all alike, as in real life."""
    wobble = random.Random(7)
    out, value = {}, last
    for n in range(days):
        out[DAY - timedelta(days=n)] = value
        value -= int(step * wobble.uniform(0.8, 1.2))
    return out


def test_the_growth_of_the_dumps_counts_when_the_account_does_not_show_it_yet():
    """The dumps have begun to grow by 60 MB a night, and 32 of them lie there. What the account
    took in the last days is less, because the old copies in it are all small."""
    dumps, taken = _daily(2_600_000_000, 60_000_000), _daily(1_800_000_000_000, 1_250_000_000)
    slow = backup_status.weeks_left(394 * 10**9, taken, {}, 32)
    right = backup_status.weeks_left(394 * 10**9, taken, dumps, 32)
    assert 44 < slow < 50 and 27 < right < 32
    # And the other way round: photos fill the account faster than the backups do.
    photos = _daily(1_800_000_000_000, 9_000_000_000)
    assert 5 < backup_status.weeks_left(394 * 10**9, photos, dumps, 32) < 8


def test_only_the_last_fifteen_days_count_and_a_gap_is_no_jump():
    """Older dumps lie in the folder too, of the time when they hardly grew. And after a night
    without a reading the next step is longer, not steeper."""
    new = _daily(2_600_000_000, 60_000_000, 15)
    before = {DAY - timedelta(days=n): min(new.values()) - n for n in range(15, 60)}
    left = backup_status.weeks_left(394 * 10**9, {}, new, 32)
    assert backup_status.weeks_left(394 * 10**9, {}, before | new, 32) == left
    every_second = {day: n for day, n in new.items() if (DAY - day).days % 2 == 0}
    gaps = backup_status.weeks_left(394 * 10**9, {}, every_second, 32)
    assert gaps == pytest.approx(left, rel=0.1)


def test_a_night_that_empties_the_trash_does_not_move_the_forecast():
    taken = _daily(1_800_000_000_000, 2_000_000_000)
    emptied = {
        day: n - (43 * 10**9 if day > DAY - timedelta(days=4) else 0) for day, n in taken.items()
    }
    before, after = (backup_status.weeks_left(394 * 10**9, t, {}, 32) for t in (taken, emptied))
    assert abs(before - after) < 1.5


def test_too_little_is_known_for_a_forecast():
    three, four = _daily(9 * GB, GB, 3), _daily(9 * GB, GB, 4)
    dumps = _daily(2 * GB, 50_000_000)
    assert backup_status.weeks_left(100 * GB, three, {}, 32) is None
    assert backup_status.weeks_left(100 * GB, four, {}, 32) == pytest.approx(14.3, abs=2)
    only_dumps = backup_status.weeks_left(100 * GB, {}, dumps, 32)
    assert backup_status.weeks_left(100 * GB, three, dumps, 32) == only_dumps
    assert backup_status.weeks_left(100 * GB, _daily(9 * GB, -GB), {}, 32) is None, "it shrinks"
    assert backup_status.weeks_left(100 * GB, _daily(9 * GB, 0), {}, 32) is None, "it stands still"
    old = {day - timedelta(days=60): n for day, n in dumps.items()} | {DAY: 2 * GB}
    assert backup_status.weeks_left(100 * GB, {}, old, 32) is None, "what grew long ago is over"


def test_fifteen_days_are_kept_and_the_dumps_beside_them_count(server):
    today = datetime.now(UTC).date()
    server["night"]()
    path, status = _status(server)
    status["drive"]["readings"] = [
        [(today - timedelta(days=n)).isoformat(), (100 - n) * GB] for n in range(40, 0, -1)
    ]
    path.write_text(json.dumps(status))
    _, _, after = server["night"]()
    kept = after["drive"]["readings"]
    assert len(kept) == 15 and kept[-1] == [today.isoformat(), 100 * GB]
    assert kept[0] == [(today - timedelta(days=14)).isoformat(), 86 * GB]
    assert after["drive"]["weeks"] == pytest.approx(100 / 7, abs=0.1)
    for n in range(1, 6):  # dumps that grow by a tenth of a GB: 32 nights of them are 3.2 GB a day
        old = server["backups"] / f"kb-{today - timedelta(days=n)}.sql.zst"
        with old.open("wb") as file:
            file.truncate(GB - n * GB // 10)
    _, _, after = server["night"]()
    assert after["drive"]["weeks"] == pytest.approx(100 / 3.2 / 7, abs=0.1)


# --- what the owner reads ----------------------------------------------------------------------
NOW = datetime(2026, 12, 27, 6, 0, tzinfo=UTC)


def _counts(age: timedelta = timedelta(hours=5), **drive: object) -> dict:
    reading = {"at": (NOW - age).isoformat(), **{k: ABOUT[k] for k in ("total", "used", "free")}}
    backup = {"offsite_enabled": True, "dump_bytes": 2 * GB, "raw_bytes": GB}
    backup["drive"] = {**reading, "trashed": 8 * GB, "weeks": 28.4, **drive}
    return {"backup": {"ended_at": NOW.isoformat(), **backup}}


@pytest.fixture
def four_weeks(monkeypatch):
    monkeypatch.setattr(settings, "kb_drive_alert_weeks", 4)


def test_the_line_of_the_week(four_weeks):
    free = "Drive: 100 GB free of 200, 8 GB in the trash"
    for counts, expected in (
        (_counts(), f"{free}, full in about 28 weeks"),
        (_counts(weeks=None), free),
        (_counts(weeks=900.0), f"{free}, full in more than 2 years"),
        (_counts(weeks=1.2), f"{free}, full in about 1 week"),
        (_counts(weeks=0.4, trashed=0), "Drive: 100 GB free of 200, full in less than a week"),
        # Two weeks without a reading: the date is said, and those weeks are gone.
        (_counts(timedelta(days=14)), f"{free}, full in about 26 weeks (read 2026-12-13)"),
        (_counts(free=None, total=None, weeks=None), "Drive: 40 GB used, 8 GB in the trash"),
    ):
        assert drive_line(counts, NOW) == [expected]
        assert expected.isascii()


def test_the_alert_of_the_morning(four_weeks, monkeypatch):
    assert drive_alert_lines(_counts(), NOW) == []
    assert drive_alert_lines(_counts(weeks=4.0), NOW - timedelta(hours=5)) == []
    assert drive_alert_lines(_counts(weeks=3.2), NOW) == [
        "ALERT: Drive is full in about 3 weeks, 100.0 GB free"
    ]
    assert drive_alert_lines(_counts(weeks=None, free=8 * GB), NOW) == [
        "ALERT: Drive has no room for 3 more nights, 8.0 GB free"
    ]
    assert drive_alert_lines(_counts(weeks=None, free=9 * GB), NOW) == []
    no_limit = _counts(free=None, total=None, weeks=None)
    assert drive_alert_lines(no_limit, NOW) == [], "an account without a limit is never full"
    monkeypatch.setattr(settings, "kb_drive_alert_weeks", 0)
    assert drive_alert_lines(_counts(weeks=0.1), NOW) == drive_line(_counts(), NOW) == []


@pytest.mark.parametrize(
    "backup",
    [
        None,
        {"missing": True},
        {"offsite_enabled": True},
        {"offsite_enabled": True, "drive": "much"},
        {"offsite_enabled": True, "drive": {"at": "yesterday", "free": 1}},
        {"offsite_enabled": True, "drive": {"at": NOW.isoformat(), "free": "1", "weeks": True}},
        {"offsite_enabled": False, "drive": _counts(weeks=0.1)["backup"]["drive"]},
    ],
)
def test_without_a_reading_there_is_no_line(four_weeks, backup):
    counts = {"backup": backup} if backup is not None else {}
    assert drive_line(counts, NOW) == drive_alert_lines(counts, NOW) == []


def test_the_alert_does_not_raise_the_push_and_stands_with_the_alerts(four_weeks, monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(
        notify, "push_until_sent", lambda lines, **kw: sent.append((lines, kw)) or True
    )
    now = datetime.now(UTC).isoformat()
    backup = {
        "ended_at": now, "last_dump_at": now, "result": "ok", "settings": {"state": "ok"},
        "offsite_enabled": True, "last_offsite_at": now, "offsite": {"state": "ok"},
    }  # fmt: skip
    drive = {"at": now, "total": 200 * GB, "used": 40 * GB, "free": 100 * GB, "weeks": 2.0}
    quiet = {"queued_drained": 3, "swap_used_pct": 90, "backup": backup}
    digest.push_run_digest(dict(quiet))
    digest.push_run_digest({**quiet, "backup": {**backup, "drive": drive}})
    (plain, how), (told, same) = sent
    assert how == same == {"page": "/status", "title": "KB: the night was good"}
    assert told == ["Needs you: Drive is full in about 2 weeks, 100.0 GB free", *plain]
    monkeypatch.setattr(settings, "kb_drive_alert_weeks", 0)
    digest.push_run_digest({**quiet, "backup": {**backup, "drive": drive}})
    assert sent[-1] == (plain, how), "0: the morning message is the same, byte for byte"


def test_the_weekly_push_gets_one_line_and_stays_under_twenty(four_weeks, monkeypatch):
    """Every line that a week can have at once."""
    counts = _counts()
    lost = {"eval_error": "KeyError", "reject_suggestions_applicable": 7}
    week = [(at, {**meta, "eval_status": "ok", "eval_hit_at_5": 0.9}) for at, meta in WEEK]
    at, last = week[-1]
    with_drive = [*week[:-1], (at, {**last, **lost, "eval_status": "error", **counts})]
    without = [*week[:-1], (at, {**last, **lost, "eval_status": "error"})]

    def push(reports) -> list[str]:
        top = [("esp32", 3), ("pump", 2), ("valve", 1)]
        return weekly_render._push_lines(
            NOW, reports, MISS_STATS, top, 42, typed_totals={"fixes": 3}, typed_diff={}
        )

    lines = push(with_drive)
    where = next(n for n, line in enumerate(lines) if line.startswith("7d: ")) + 1
    assert lines[where] == "Drive: 100 GB free of 200, 8 GB in the trash, full in about 28 weeks"
    assert lines[:where] + lines[where + 1 :] == push(without)
    assert len(lines) == 18 < weekly_render.PUSH_MAX_LINES and all(ln.isascii() for ln in lines)
    assert lines[-1] == "full table: kb-system item 42" and lines[-2].startswith("fleet: ")
    monkeypatch.setattr(settings, "kb_drive_alert_weeks", 0)
    assert push(with_drive) == push(without)


def test_from_the_status_file_to_both_pushes(kb, server, four_weeks, monkeypatch):
    """The record of a real run of backup.sh, through the report in the database."""
    server["night"]()
    path, status = _status(server)
    status["drive"]["weeks"] = 3.0
    settings.kb_state_dir.mkdir(parents=True, exist_ok=True)
    (settings.kb_state_dir / "backup-last.json").write_text(json.dumps(status))
    counts = {"queued_drained": 3}
    report = run_report._write_report(counts)
    with db.transaction() as conn:  # the weekly report takes completed nights only
        conn.execute(
            "UPDATE items SET created_at = now() - interval '1 day' WHERE id = %s", (report,)
        )
    assert "ALERT: Drive is full in about 3 weeks, 100.0 GB free" in digest.digest_lines(counts)
    sent: list[list[str]] = []
    monkeypatch.setattr(settings, "kb_weekly_report", True)
    monkeypatch.setattr(settings, "kb_weekly_day", "sun")
    monkeypatch.setattr(
        weekly.notify, "push_digest", lambda lines, **kw: sent.append(lines) or True
    )
    sunday = datetime.now() + timedelta(days=(6 - datetime.now().weekday()) % 7 or 7)
    assert weekly.maybe_weekly({}, now=sunday) is True
    (lines,) = sent
    assert [line for line in lines if line.startswith("Drive: 100 GB free of 200")]


def test_the_setting_is_off_until_somebody_sets_it():
    assert type(settings).model_fields["kb_drive_alert_weeks"].default == 0
    assert "\nKB_DRIVE_ALERT_WEEKS=4\n" in (Path(REPO) / ".env.example").read_text()
