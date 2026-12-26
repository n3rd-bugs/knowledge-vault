"""A backup that lost rows must not replace a good one (scripts/backup.sh, --accept-fewer).

No code deletes items, chunks, relations or stored originals, so a lower number is a loss.
Any count used to pass: two such nights replaced both offsite copies, and every leg read ok.

The script runs as in test_backup_archive.py, with a `docker` stub that serves the dump of
the moment. Here the archive disk and the upload work too (stubs for age and rclone), so
the tests can show that a suspect reaches neither.
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from kbworker.digest_backup_lines import backup_alert_lines
from tests.test_backup_archive import BACKUP, POST_PASS, _night, _rig, _run, _status, _stub
from tests.test_offsite_backup import STUB_RCLONE, _write_stub

GOOD = {"items": 3, "chunks": 2, "relations": 2}
RECIPIENT = "age1" + "a" * 58
# `age -r KEY -o OUT IN` for the upload, and `age -r KEY` between two pipes for the settings.
AGE = 'if [[ "$3" == -o ]]; then cat "$5" > "$4"; else cat; fi'


def _rows(tmp_path: Path, **counts: int | range) -> None:
    """What the next pg_dump returns: GOOD, unless a table is named."""
    text = ""
    for table, n in (GOOD | counts).items():
        ids = range(n) if isinstance(n, int) else n
        rows = "".join(f"{i}\tx\n" for i in ids)
        text += f"COPY public.{table} (id, title) FROM stdin;\n{rows}\\.\n"
    (tmp_path / "fake.sql").write_text(text)


@pytest.fixture()
def night(tmp_path):
    """A server whose first night was good and reached every place a copy goes to."""
    remote = tmp_path / "remote"
    rig = _rig(
        tmp_path,
        offsite=True,
        extra_env=f"KB_RCLONE_REMOTE={remote}\nKB_AGE_RECIPIENT={RECIPIENT}\nKB_OFFSITE_KEEP=2\n"
        f"KB_SECRETS_RECIPIENT={RECIPIENT}\nKB_SETTINGS_BACKUP_PATHS=test.env\n"
        "COMPOSE_PROFILES=\n",  # no container store, so the settings copy is whole
    )
    remote.mkdir()
    bindir = tmp_path / "bin"
    _stub(bindir, "age", AGE)
    _write_stub(bindir, "rclone", STUB_RCLONE)
    rig["env"].update(
        KB_AGE_BIN=str(bindir / "age"),
        KB_RCLONE_BIN=str(bindir / "rclone"),
        STUB_LOG=str(tmp_path / "stub.log"),
    )
    _rows(tmp_path)
    first = _run(BACKUP, rig["env"])
    assert first.returncode == 0, first.stderr
    rig.update(tmp=tmp_path, remote=remote, today=_night(0))
    return rig


def _files(*places: Path) -> dict[str, bytes]:
    return {
        str(p): p.read_bytes()
        for place in places
        for p in sorted(place.rglob("*"))
        if p.is_file() and not p.name.startswith(".")
    }


def _everywhere(rig: dict) -> dict[str, bytes]:
    return _files(rig["backups"], rig["archive"], rig["remote"])


def _decoded(path: Path) -> str:
    return subprocess.run(
        ["zstd", "-dcqf", str(path)], capture_output=True, check=True
    ).stdout.decode()


def _yesterday(rig: dict) -> None:
    """Move the good night's local files one day back, as after midnight UTC."""
    for path in rig["backups"].glob(f"kb-*{rig['today']}*"):
        path.rename(path.with_name(path.name.replace(rig["today"], _night(1))))


@pytest.mark.parametrize("table", ["items", "chunks", "relations"])
@pytest.mark.parametrize("same_date", [True, False])
def test_a_dump_with_fewer_rows_replaces_nothing(night, table, same_date):
    """The run after the pass and the next 00:30 run share a UTC date, so the good dump that
    is in danger first carries today's own name."""
    if not same_date:
        _yesterday(night)
    before = _everywhere(night)
    _, good = _status(night)
    _rows(night["tmp"], **{table: GOOD[table] - 1})

    proc = _run(BACKUP, night["env"])

    assert proc.returncode == 1
    lost = f"{table} {GOOD[table]} -> {GOOD[table] - 1}"
    assert f"SUSPECT — {lost}." in proc.stderr and "--accept-fewer" in proc.stderr
    after = _everywhere(night)
    suspect = night["backups"] / f"kb-{night['today']}.sql.zst.suspect"
    assert _decoded(suspect) == (night["tmp"] / "fake.sql").read_text()
    new = {name for name in after if name not in before}
    raw = night["backups"] / f"kb-raw-{night['today']}.tar.zst"
    # the originals are complete, so today's raw archive is a good one
    assert new == {str(suspect)} | (set() if same_date else {str(raw), f"{raw}.counts"})
    changed = {name for name in before if after.get(name) != before[name]}
    assert changed <= {str(raw)}, "no good dump, archive or offsite copy was touched"

    _, record = _status(night)
    assert record["result"] == "failed" and record["suspect"] == lost
    for key in ("last_dump_at", "dump_bytes", "settings", "archive", "offsite", "last_offsite_at"):
        assert record[key] == good[key], f"{key} still describes the last good night"


def test_a_suspect_run_prunes_nothing(night):
    old = [night["backups"] / f"kb-{_night(age)}.sql.zst" for age in range(1, 40)]
    for path in old:
        path.write_bytes(b"an older dump")
    _rows(night["tmp"], items=1)
    assert _run(BACKUP, night["env"], "--local-only").returncode == 1
    assert all(path.exists() for path in old)
    assert _run(BACKUP, night["env"], "--local-only", "--accept-fewer").returncode == 0
    assert sum(path.exists() for path in old) < 25, "the accepted run prunes again"


def test_the_night_cannot_hide_a_loss(night):
    """00:30 finds the loss, the pass then adds more rows than were lost, and the backup after
    it has the highest count so far. It is still a suspect, until the owner says otherwise."""
    good = night["backups"] / f"kb-{night['today']}.sql.zst"
    kept = good.read_bytes()
    _rows(night["tmp"], items=2)
    assert _run(BACKUP, night["env"]).returncode == 1
    _rows(night["tmp"], items=50)
    after_pass = _run(BACKUP, night["env"], *POST_PASS)
    assert after_pass.returncode == 1
    assert f"kb-{night['today']}.sql.zst.suspect was never accepted" in after_pass.stderr
    assert good.read_bytes() == kept

    accepted = _run(BACKUP, night["env"], "--accept-fewer")
    assert accepted.returncode == 0, accepted.stderr
    assert "accepted:" in accepted.stdout
    assert "items=50" in Path(f"{good}.counts").read_text()
    _, record = _status(night)
    assert record["result"] == "ok" and "suspect" not in record
    # once: the next loss is a suspect again, the next good night is not
    assert _run(BACKUP, night["env"]).returncode == 0
    _rows(night["tmp"], items=49)
    assert _run(BACKUP, night["env"]).returncode == 1


def test_more_new_items_than_lost_ones_are_still_a_loss(night):
    counts = night["backups"] / f"kb-{night['today']}.sql.zst.counts"
    counts.write_text("items=3\nchunks=2\nrelations=2\n")
    _rows(night["tmp"], items=range(1000, 0, -1))
    assert _run(BACKUP, night["env"]).returncode == 0
    _rows(night["tmp"], items=range(301, 1501))
    proc = _run(BACKUP, night["env"])
    assert proc.returncode == 1 and "SUSPECT — 300 earlier items missing" in proc.stderr
    assert "items_max=1000\n" in counts.read_text()
    assert _run(BACKUP, night["env"], "--accept-fewer").returncode == 0
    assert "items_max=1500\n" in counts.read_text()
    assert _run(BACKUP, night["env"]).returncode == 0


def test_the_newest_earlier_count_is_the_yardstick(night):
    _yesterday(night)
    backups = night["backups"]
    for name, items in ((_night(2), 900), ("2099-01-01", 999)):
        (backups / f"kb-{name}.sql.zst.counts").write_text(
            f"items={items}\nchunks=9\nrelations=9\n"
        )
    (backups / f"kb-{night['today']}.sql.zst.counts").write_text("")  # cut off: says nothing
    _rows(night["tmp"], items=2)
    proc = _run(BACKUP, night["env"], "--local-only")
    assert proc.returncode == 1 and "SUSPECT — items 3 -> 2." in proc.stderr


def test_a_lost_original_is_a_suspect_and_an_upload_part_is_not(night):
    raw = night["tmp"] / "raw"
    for name in ("acme/one.zst", ".uploads/abc.part", ".session-locks/x.lock"):
        (raw / name).parent.mkdir(exist_ok=True)
        (raw / name).write_text("x")
    assert _run(BACKUP, night["env"]).returncode == 0
    archive = night["backups"] / f"kb-raw-{night['today']}.tar.zst"
    assert Path(f"{archive}.counts").read_text() == "raw_files=2\n"
    # the nightly pass sweeps abandoned parts: not a loss
    (raw / ".uploads/abc.part").unlink()
    (raw / ".session-locks/x.lock").unlink()
    assert _run(BACKUP, night["env"]).returncode == 0

    before = _everywhere(night)
    (raw / "acme/one.zst").unlink()
    proc = _run(BACKUP, night["env"])
    assert proc.returncode == 1 and "SUSPECT — raw_files 2 -> 1." in proc.stderr
    after = _everywhere(night)
    assert after[str(archive)] == before[str(archive)]
    assert {n for n in after if n not in before} == {f"{archive}.suspect"}
    assert _files(night["archive"], night["remote"]).items() <= before.items()
    _, record = _status(night)
    assert record["suspect"] == "raw_files 2 -> 1" and record["sidecar_ok"], "the dump is good"
    assert _run(BACKUP, night["env"], "--accept-fewer").returncode == 0


@pytest.mark.parametrize("tar_status,zstd_status", [(0, 0), (1, 0), (2, 0), (1, 1)])
def test_an_original_that_arrives_after_tar_is_not_counted(night, tar_status, zstd_status):
    tar = shutil.which("tar")
    _stub(
        night["tmp"] / "bin",
        "tar",
        f'"{tar}" "$@" || exit 2\n'
        f'if [[ "$1" == -C ]]; then touch "$KB_RAW/late.txt"; exit {tar_status}; fi',
    )
    if zstd_status:
        _stub(
            night["tmp"] / "bin",
            "zstd",
            f'"{shutil.which("zstd")}" "$@" || exit 2\n'
            'if [[ "$1" == -9 && "$*" == *kb-raw-* ]]; then exit 1; fi',
        )
    proc = _run(BACKUP, night["env"])
    if tar_status == 2 or zstd_status:
        assert proc.returncode == (zstd_status or tar_status)
        return
    assert proc.returncode == 0, proc.stderr
    assert ("originals changed" in proc.stderr) == (tar_status == 1)
    assert (night["tmp"] / "raw/late.txt").exists()
    (counts,) = night["backups"].glob("kb-raw-*.counts")
    assert counts.read_text() == "raw_files=1\n"


def test_a_missing_raw_folder_is_a_suspect(night):
    shutil.rmtree(night["tmp"] / "raw")
    proc = _run(BACKUP, night["env"], "--local-only")
    assert proc.returncode == 1 and "SUSPECT — KB_RAW is gone." in proc.stderr


def test_a_dump_that_fails_its_check_does_not_replace_the_days_good_one(night):
    good = night["backups"] / f"kb-{night['today']}.sql.zst"
    kept = good.read_bytes()
    _rows(night["tmp"], items=9)
    zstd = shutil.which("zstd")
    _stub(night["tmp"] / "bin", "zstd", f'[[ "$1" != -t ]] || exit 1\nexec {zstd} "$@"')
    proc = _run(BACKUP, night["env"], "--local-only")
    assert proc.returncode == 1 and "integrity check" in proc.stderr
    assert good.read_bytes() == kept
    # the next run, on another date, removes what the dead one left behind
    (left,) = night["backups"].glob("kb-*.sql.zst.tmp")
    left.rename(left.with_name(f"kb-{_night(1)}.sql.zst.tmp"))
    (night["tmp"] / "bin" / "zstd").unlink()
    assert _run(BACKUP, night["env"], "--local-only").returncode == 0
    assert not list(night["backups"].glob("*.tmp"))


def test_old_suspects_do_not_pile_up(night):
    old, young = (night["backups"] / f"kb-{_night(n)}.sql.zst.suspect" for n in (20, 3))
    for path, days in ((old, 20), (young, 3)):
        path.write_bytes(b"accepted since")
        when = (dt.datetime.now() - dt.timedelta(days=days)).timestamp()
        os.utime(path, (when, when))
    proc = _run(BACKUP, night["env"], "--local-only")
    assert proc.returncode == 0, proc.stderr
    assert not old.exists() and young.exists()


def test_a_run_that_dies_early_says_nothing_about_the_other_copies(night):
    """The database is down: the unit fails and pages. The status must not add that the
    settings were skipped, because the run never came that far. And the push must not read
    like one of a good night: it names the failed run, but does not raise the alarm again."""
    _, good = _status(night)
    assert good["settings"]["state"] == "ok" and backup_alert_lines({"backup": good}) == []
    _stub(night["tmp"] / "bin", "docker", "exit 1")
    assert _run(BACKUP, night["env"]).returncode != 0
    _, record = _status(night)
    assert record["result"] == "failed" and "suspect" not in record
    for key in ("settings", "archive", "offsite", "last_dump_at", "dump_bytes"):
        assert record[key] == good[key], key
    assert backup_alert_lines({"backup": record}) == ["ALERT: the last backup run failed"]
    assert backup_alert_lines({"backup": record}, unpaged=True) == []


@pytest.mark.parametrize("fault", ["upload", "archive disk"])
def test_a_lost_settings_key_shows_although_the_run_fails_later(night, fault):
    """A run that skips the settings and then fails knows more about them than the last one.
    Read as "never came that far", the key could be missing for as long as the upload failed."""
    envfile = night["envfile"]
    envfile.write_text(
        envfile.read_text().replace(f"KB_SECRETS_RECIPIENT={RECIPIENT}", "KB_SECRETS_RECIPIENT=")
    )
    if fault == "upload":
        night["env"]["STUB_FAIL_CMD"] = "copy"
    else:
        (night["tmp"] / "disk2.mounted").unlink()
    assert _run(BACKUP, night["env"]).returncode == 1
    path, record = _status(night)
    leg = "offsite" if fault == "upload" else "archive"
    assert record[leg]["state"] == "failed" and record["settings"]["state"] == "skipped"
    assert "ALERT: backup settings skipped" in backup_alert_lines({"backup": record}, unpaged=True)

    # the next one dies before it comes to the settings: still the last thing known about them
    _stub(night["tmp"] / "bin", "docker", "exit 1")
    assert _run(BACKUP, night["env"]).returncode != 0
    assert _status(night)[1]["settings"]["state"] == "skipped"
    # and where nothing is known, nothing is claimed
    path.unlink()
    assert _run(BACKUP, night["env"]).returncode != 0
    assert "settings" not in " ".join(backup_alert_lines({"backup": _status(night)[1]}))


def test_the_clock_of_the_dump_is_not_the_end_of_the_upload(night):
    """The upload can take three hours. The status said the dump was made after it."""
    dump = night["backups"] / f"kb-{night['today']}.sql.zst"
    _, record = _status(night)
    made = dt.datetime.fromisoformat(record["last_dump_at"])
    assert made.timestamp() == pytest.approx(dump.stat().st_mtime, abs=0.001)
    assert made < dt.datetime.fromisoformat(record["ended_at"])
