"""The archive tier (owner decision 2026-11-29): Google Drive keeps only the newest
KB_OFFSITE_KEEP nights, so the older checkpoints live on a local backup disk.

backup.sh runs hermetically, as in test_backup_local.py:
- a `docker` stub serves a tiny pg_dump-shaped text, and real zstd/awk/tar do the rest;
- KB_ENV_FILE points at a test env, so the repo .env is never read;
- a `mountpoint` stub (KB_MOUNTPOINT_BIN) plays the backup disk being mounted or not.

The retention is checked against an independent Python oracle over three years of
synthetic nights, with gaps in them.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BACKUP = REPO / "scripts" / "backup.sh"
ARCHIVE = REPO / "scripts" / "archive.sh"

FAKE_DUMP = (
    "--\n-- PostgreSQL database dump\n--\n"
    "COPY public.items (id, title) FROM stdin;\n1\tone\n2\ttwo\n\\.\n"
    "COPY public.chunks (id, item_id, embedding) FROM stdin;\n1\t1\t\\N\n\\.\n"
    "COPY public.relations (src, dst) FROM stdin;\n1\t2\n\\.\n"
)


def _rig(
    tmp_path: Path,
    *,
    mounted: bool = True,
    archive_dir: Path | None = None,
    offsite: bool = False,
    extra_env: str = "",
) -> dict:
    home, backups, raw, bindir, disk = (
        tmp_path / n for n in ("home", "backups", "raw", "bin", "disk2")
    )
    for d in (home, backups, raw, bindir, disk):
        d.mkdir()
    (raw / "transcript.txt").write_text("original bytes\n")
    dump = tmp_path / "fake.sql"
    dump.write_text(FAKE_DUMP)
    docker = bindir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        f'  "exec kb-db pg_dump"*) cat "{dump}";;\n'
        '  *) echo "docker stub: unexpected: $*" >&2; exit 9;;\n'
        "esac\n"
    )
    docker.chmod(0o755)
    flag = tmp_path / "disk2.mounted"
    if mounted:
        flag.touch()
    mountpoint = bindir / "mountpoint"
    # mounted <=> the flag file exists AND the path asked about is the disk itself
    mountpoint.write_text(
        f'#!/usr/bin/env bash\n[[ "$1" == "-q" && "$2" == "{disk}" && -e "{flag}" ]]\n'
    )
    mountpoint.chmod(0o755)
    archive = archive_dir if archive_dir is not None else disk / "kb-archive"
    envfile = tmp_path / "test.env"
    envfile.write_text(
        f"KB_BACKUPS={backups}\nKB_RAW={raw}\n"
        f"KB_OFFSITE_ENABLED={'true' if offsite else 'false'}\n"
        "KB_OFFSITE_CONF=/dev/null\n"
        f"KB_RCLONE_CONF_DIR={tmp_path / 'no-rclone'}\n"
        f"KB_ARCHIVE_DIR={archive}\nKB_ARCHIVE_MOUNT={disk}\n" + extra_env
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("KB_")}
    env.update(
        {
            "PATH": f"{bindir}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(home),
            "KB_ENV_FILE": str(envfile),
            "KB_MOUNTPOINT_BIN": str(mountpoint),
        }
    )
    return {"backups": backups, "archive": archive, "disk": disk, "env": env, "envfile": envfile}


def _run(script: Path, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script), *args], env=env, capture_output=True, text=True, timeout=300
    )


def _mode(p: Path) -> str:
    return oct(p.stat().st_mode & 0o777)


# ------------------------------------------------------------- store (backup.sh)


def test_archive_script_parses_clean_and_is_executable():
    assert os.access(ARCHIVE, os.X_OK)
    proc = subprocess.run(["bash", "-n", str(ARCHIVE)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_every_run_stores_a_verified_copy_of_dump_counts_and_raw_archive(tmp_path):
    rig = _rig(tmp_path)
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 0, proc.stderr
    assert "archive tier OK" in proc.stdout
    local = sorted(p.name for p in rig["backups"].glob("kb-*.zst"))
    assert len(local) == 2, local  # one dump + one raw archive
    for name in local + [n + ".counts" for n in local if n.endswith(".sql.zst")]:
        src, dst = rig["backups"] / name, rig["archive"] / name
        assert dst.read_bytes() == src.read_bytes(), f"{name} differs from its source"
        assert _mode(dst) == "0o600"
    assert _mode(rig["archive"]) == "0o700"
    assert not list(rig["archive"].glob(".*.tmp")), "no temp copy is left behind"


def test_the_tier_is_off_without_an_archive_dir(tmp_path):
    rig = _rig(tmp_path)
    rig["envfile"].write_text(
        rig["envfile"].read_text().replace(f"KB_ARCHIVE_DIR={rig['archive']}", "KB_ARCHIVE_DIR=")
    )
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 0, proc.stderr
    assert "archive tier" not in proc.stdout and "archive:" not in proc.stderr
    assert not rig["archive"].exists()


def test_an_unmounted_disk_fails_the_run_but_writes_nothing_and_keeps_the_local_backup(tmp_path):
    rig = _rig(tmp_path, mounted=False)
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 1
    assert "not mounted" in proc.stderr and "ARCHIVE COPY FAILED" in proc.stderr
    assert not rig["archive"].exists(), "nothing may be written under an empty mountpoint"
    assert list(rig["backups"].glob("kb-*.sql.zst")), "the local backup is intact"


def test_an_archive_dir_outside_the_mount_is_refused_even_through_dotdot(tmp_path):
    for label in ("plain", "dotdot"):
        rig_dir = tmp_path / label
        rig_dir.mkdir()
        if label == "plain":
            target = rig_dir / "elsewhere" / "kb-archive"
        else:  # textually under the mount, really outside it
            target = rig_dir / "disk2" / ".." / "elsewhere" / "kb-archive"
        rig = _rig(rig_dir, archive_dir=target)
        proc = _run(BACKUP, rig["env"], "--local-only")
        assert proc.returncode == 1, proc.stdout
        assert "is not a subdirectory" in proc.stderr, label
        assert not (rig_dir / "elsewhere").exists(), label


def test_an_archive_failure_still_lets_the_offsite_push_run_then_fails_the_run(tmp_path):
    """The offsite leg (which fails fast, offline, on the empty recipient) is still
    attempted after the archive copy failed, and the run then fails as a whole."""
    rig = _rig(tmp_path, mounted=False, offsite=True)
    proc = _run(BACKUP, rig["env"])
    assert proc.returncode == 1
    assert "ARCHIVE COPY FAILED" in proc.stderr
    assert "OFFSITE PUSH FAILED" in proc.stderr, "the push ran after the archive failure"


def test_store_refuses_anything_that_is_not_a_backup_artifact(tmp_path):
    rig = _rig(tmp_path)
    evil = tmp_path / "evil.sql.zst"
    evil.write_text("x")
    proc = _run(ARCHIVE, rig["env"], "store", str(evil))
    assert proc.returncode == 1 and "not a backup artifact name" in proc.stderr
    assert not list(rig["archive"].glob("*.zst"))


def test_retention_knobs_are_validated(tmp_path):
    for bad in ("0", "abc", "-3"):
        rig_dir = tmp_path / f"bad{bad}"
        rig_dir.mkdir()
        rig = _rig(rig_dir, extra_env=f"KB_ARCHIVE_KEEP_DAILY={bad}\n")
        proc = _run(ARCHIVE, rig["env"], "prune")
        assert proc.returncode == 1 and "KB_ARCHIVE_KEEP_DAILY" in proc.stderr, bad
    rig_dir = tmp_path / "octal"
    rig_dir.mkdir()
    rig = _rig(rig_dir, extra_env="KB_ARCHIVE_KEEP_DAILY=08\n")
    proc = _run(ARCHIVE, rig["env"], "prune")
    assert proc.returncode == 0, proc.stderr  # "08" is eight, not a bad octal number


# -------------------------------------------------------------------- retention


def _nights() -> list[dt.date]:
    """About three years of nightly dates, with gaps: every 13th night is missing,
    and the 1st-3rd of every fifth month too (so "earliest of the month" is not
    always the 1st, and "earliest of the week" is not always a Monday)."""
    out, d = [], dt.date(2024, 1, 1)
    while d <= dt.date(2026, 11, 29):
        skip = d.toordinal() % 13 == 0 or (d.month % 5 == 0 and d.day <= 3)
        if not skip:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _oracle(dates: list[dt.date], daily: int, weekly: int) -> set[dt.date]:
    newest = sorted(dates, reverse=True)
    keep = set(newest[:daily])
    first_week: dict[tuple[int, int], dt.date] = {}
    first_month: dict[tuple[int, int], dt.date] = {}
    for d in sorted(dates):
        iso = d.isocalendar()
        first_week.setdefault((iso[0], iso[1]), d)
        first_month.setdefault((d.year, d.month), d)
    for wk in sorted(first_week, reverse=True)[:weekly]:
        keep.add(first_week[wk])
    keep.update(first_month.values())
    return keep


def test_prune_keeps_30_daily_52_weekly_and_every_month_per_family(tmp_path):
    rig = _rig(tmp_path)
    arch = rig["archive"]
    arch.mkdir(mode=0o700)
    dates = _nights()
    for d in dates:
        (arch / f"kb-{d}.sql.zst").write_text("dump")
        (arch / f"kb-{d}.sql.zst.counts").write_text("items=1\n")
        (arch / f"kb-raw-{d}.tar.zst").write_text("raw")
    # things the prune must never touch
    (arch / "from-drive").mkdir()
    (arch / "from-drive" / "kb-2024-02-02.sql.zst.age").write_text("rescued")
    (arch / "notes.txt").write_text("owner notes")
    (arch / "kb-2026-13-45.sql.zst").write_text("unparseable date")

    proc = _run(ARCHIVE, rig["env"], "prune")
    assert proc.returncode == 0, proc.stderr

    want = _oracle(dates, 30, 52)
    kept_dumps = {
        dt.date.fromisoformat(p.name[3:13])
        for p in arch.glob("kb-2*.sql.zst")
        if p.name != "kb-2026-13-45.sql.zst"
    }
    kept_raw = {dt.date.fromisoformat(p.name[7:17]) for p in arch.glob("kb-raw-*.tar.zst")}
    assert kept_dumps == want
    assert kept_raw == want, "the raw family follows the same rule, counted on its own"
    counts = {dt.date.fromisoformat(p.name[3:13]) for p in arch.glob("kb-2*.sql.zst.counts")}
    assert counts == want, "a .counts sidecar lives and dies with its dump"
    assert (arch / "from-drive" / "kb-2024-02-02.sql.zst.age").exists()
    assert (arch / "notes.txt").exists()
    assert (arch / "kb-2026-13-45.sql.zst").exists(), "an unparseable date is never deleted"
    # sanity on the oracle itself: 30 daily + weekly for a year + 35 months, overlapping
    assert 30 + 35 < len(want) < 30 + 52 + 35


def test_a_second_prune_is_a_no_op(tmp_path):
    rig = _rig(tmp_path)
    arch = rig["archive"]
    arch.mkdir(mode=0o700)
    for d in _nights()[-400:]:
        (arch / f"kb-{d}.sql.zst").write_text("dump")
    assert _run(ARCHIVE, rig["env"], "prune").returncode == 0
    first = sorted(p.name for p in arch.iterdir())
    proc = _run(ARCHIVE, rig["env"], "prune")
    assert proc.returncode == 0
    assert sorted(p.name for p in arch.iterdir()) == first
    assert ", 0 pruned" in proc.stderr


# ------------------------------------------- review fixes (2026-11-29 adversarial)


def _stub(bindir: Path, name: str, body: str) -> None:
    p = bindir / name
    p.write_text("#!/usr/bin/env bash\n" + body + "\n")
    p.chmod(0o755)


def test_an_archive_failure_alone_fails_the_nightly_run(tmp_path):
    """Offsite off, disk2 absent: the normal outage state must still page."""
    rig = _rig(tmp_path, mounted=False)
    proc = _run(BACKUP, rig["env"])
    assert proc.returncode == 1
    assert "ARCHIVE COPY FAILED" in proc.stderr
    assert "catches the missed night up" in proc.stderr


def test_an_archive_failure_fails_the_run_even_when_the_push_succeeds(tmp_path):
    import shutil

    import pytest

    if not (shutil.which("age-keygen") and shutil.which("rclone")):
        pytest.skip("needs real age-keygen + rclone")
    key = tmp_path / "age.key"
    res = subprocess.run(["age-keygen", "-o", str(key)], capture_output=True, text=True)
    recipient = res.stderr.strip().split()[-1]
    remote = tmp_path / "remote"
    remote.mkdir()
    rig = _rig(
        tmp_path,
        mounted=False,
        offsite=True,
        extra_env=f"KB_RCLONE_REMOTE={remote}\nKB_AGE_RECIPIENT={recipient}\nKB_OFFSITE_KEEP=2\n",
    )
    proc = _run(BACKUP, rig["env"])
    assert "offsite push OK (dump)" in proc.stdout, proc.stderr
    assert proc.returncode == 1 and "ARCHIVE COPY FAILED" in proc.stderr


def test_an_unset_mount_is_refused_rather_than_skipping_the_guard(tmp_path):
    rig = _rig(tmp_path, mounted=False)
    rig["envfile"].write_text(
        rig["envfile"].read_text().replace(f"KB_ARCHIVE_MOUNT={rig['disk']}", "KB_ARCHIVE_MOUNT=")
    )
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 1 and "KB_ARCHIVE_MOUNT must be set" in proc.stderr
    assert not rig["archive"].exists()


def test_the_mount_itself_or_the_local_backup_dir_is_refused_as_the_archive(tmp_path):
    for label in ("mount", "backups"):
        rig_dir = tmp_path / label
        rig_dir.mkdir()
        target = rig_dir / "disk2" if label == "mount" else rig_dir / "disk2" / "kb"
        rig = _rig(rig_dir, archive_dir=target)
        if label == "backups":  # KB_BACKUPS pointed INTO the archive location
            rig["envfile"].write_text(
                rig["envfile"]
                .read_text()
                .replace(f"KB_BACKUPS={rig['backups']}", f"KB_BACKUPS={target}")
            )
        proc = _run(BACKUP, rig["env"], "--local-only")
        assert proc.returncode == 1, label
        msg = "not a subdirectory" if label == "mount" else "may not be KB_BACKUPS"
        assert msg in proc.stderr, (label, proc.stderr)


def test_a_failed_flush_to_disk_installs_nothing_and_leaves_no_temp(tmp_path):
    rig = _rig(tmp_path)
    bindir = Path(rig["env"]["PATH"].split(os.pathsep)[0])
    _stub(bindir, "sync", 'echo "sync stub: EIO" >&2; exit 1')
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 1 and "flushing the copy" in proc.stderr
    assert not list(rig["archive"].glob("kb-*")), "no file may appear under a real name"
    assert not list(rig["archive"].glob(".*.tmp")), "the temp copy is cleaned up"


def test_a_hanging_copy_is_cut_off_and_the_backup_lock_is_released(tmp_path):
    import fcntl

    rig = _rig(tmp_path, extra_env="KB_ARCHIVE_TIMEOUT=3\n")
    bindir = Path(rig["env"]["PATH"].split(os.pathsep)[0])
    _stub(bindir, "cp", '/usr/bin/cp "$@"; exec sleep 60')  # the temp exists when cut off
    t0 = time.monotonic()
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert time.monotonic() - t0 < 45, "the archive leg must be bounded"
    assert proc.returncode == 1 and "ARCHIVE COPY FAILED" in proc.stderr
    with open(rig["backups"] / ".backup.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if still held
    with open(rig["archive"] / ".archive.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # nothing of the call outlived it
    assert not list(rig["archive"].glob(".*.tmp")), "the in-flight temp was removed"


def _night(days_ago: int) -> str:
    return (dt.datetime.now(dt.UTC).date() - dt.timedelta(days=days_ago)).isoformat()


def _zst(path: Path, text: str) -> None:
    """A real zstd frame (catch-up decodes every candidate before archiving it)."""
    subprocess.run(["zstd", "-q", "-f", "-o", str(path)], input=text.encode(), check=True)


def test_a_failed_sidecar_never_pairs_a_new_dump_with_old_counts(tmp_path):
    rig = _rig(tmp_path)
    src = rig["backups"] / f"kb-{_night(1)}.sql.zst"
    arch = rig["archive"]
    src.write_text("dump-v1")
    Path(f"{src}.counts").write_text("items=100\n")
    assert _run(ARCHIVE, rig["env"], "store", str(src)).returncode == 0
    # v2: the sidecar copy fails (stands in for EIO) -> the old pair stays intact
    src.write_text("dump-v2-NEWER")
    Path(f"{src}.counts").write_text("items=200\n")
    Path(f"{src}.counts").chmod(0o000)
    assert _run(ARCHIVE, rig["env"], "store", str(src)).returncode == 1
    assert (arch / src.name).read_text() == "dump-v1", "the old pair is left intact"
    assert (arch / f"{src.name}.counts").read_text() == "items=100\n"
    # v3: a sidecar OLDER than its dump is a leftover -> the dump goes alone
    Path(f"{src}.counts").chmod(0o600)
    os.utime(f"{src}.counts", (1, 1))
    src.write_text("dump-v3")
    assert _run(ARCHIVE, rig["env"], "store", str(src)).returncode == 0
    assert (arch / src.name).read_text() == "dump-v3"
    assert not (arch / f"{src.name}.counts").exists(), "never a dump with another run's counts"


def _local_nights(rig: dict, ages: list[int]) -> list[str]:
    nights = [_night(a) for a in ages]
    for d in nights:
        _zst(rig["backups"] / f"kb-{d}.sql.zst", f"dump {d}")
        _zst(rig["backups"] / f"kb-raw-{d}.tar.zst", f"raw {d}")
    return nights


def _seed(rig: dict, night: str) -> None:
    """Archive one night while every other local night is hidden."""
    hold = rig["backups"] / "hold"
    hold.mkdir(exist_ok=True)
    for p in list(rig["backups"].glob("kb-*.zst")):
        if night not in p.name:
            p.rename(hold / p.name)
    names = [f"kb-{night}.sql.zst", f"kb-raw-{night}.tar.zst"]
    assert (
        _run(ARCHIVE, rig["env"], "store", *(str(rig["backups"] / n) for n in names)).returncode
        == 0
    )
    for p in hold.iterdir():
        p.rename(rig["backups"] / p.name)


def _decoded(path: Path) -> str:
    return subprocess.run(
        ["zstd", "-dcq", str(path)], capture_output=True, check=True
    ).stdout.decode()


def test_catch_up_archives_the_nights_a_failed_run_missed_tonight_first(tmp_path):
    rig = _rig(tmp_path)
    nights = _local_nights(rig, [4, 3, 2, 1])
    _seed(rig, nights[0])
    tonight = nights[-1]
    proc = _run(
        ARCHIVE,
        rig["env"],
        "store",
        str(rig["backups"] / f"kb-{tonight}.sql.zst"),
        str(rig["backups"] / f"kb-raw-{tonight}.tar.zst"),
    )
    assert proc.returncode == 0, proc.stderr
    for d in nights:
        assert _decoded(rig["archive"] / f"kb-{d}.sql.zst") == f"dump {d}"
        assert _decoded(rig["archive"] / f"kb-raw-{d}.tar.zst") == f"raw {d}"
    assert proc.stderr.count("catch-up: stored") == 4  # 2 missed nights x 2 families
    assert proc.stderr.index(f"stored kb-{tonight}.sql.zst") < proc.stderr.index("catch-up")


def test_catch_up_skips_a_corrupt_night_but_stores_tonight_and_the_rest(tmp_path):
    rig = _rig(tmp_path)
    nights = _local_nights(rig, [4, 3, 2, 1])
    _seed(rig, nights[0])
    (rig["backups"] / f"kb-{nights[1]}.sql.zst").write_bytes(b"not zstd: a failed run's leftover")
    tonight = nights[-1]
    proc = _run(
        ARCHIVE,
        rig["env"],
        "store",
        str(rig["backups"] / f"kb-{tonight}.sql.zst"),
        str(rig["backups"] / f"kb-raw-{tonight}.tar.zst"),
    )
    assert proc.returncode == 0, "an old night that cannot be caught up is a warning"
    assert "catch-up skipped" in proc.stderr and "fails the zstd integrity check" in proc.stderr
    arch = rig["archive"]
    assert not (arch / f"kb-{nights[1]}.sql.zst").exists(), "a corrupt night is never archived"
    assert (arch / f"kb-raw-{nights[1]}.tar.zst").exists(), "its healthy raw archive still is"
    for d in (nights[2], tonight):
        assert (arch / f"kb-{d}.sql.zst").exists() and (arch / f"kb-raw-{d}.tar.zst").exists()


def test_a_bogus_name_in_the_archive_does_not_block_catch_up(tmp_path):
    rig = _rig(tmp_path)
    nights = _local_nights(rig, [3, 2, 1])
    _seed(rig, nights[0])
    (rig["archive"] / "kb-2026-13-45.sql.zst").write_text("planted, unparseable")
    tonight = nights[-1]
    proc = _run(ARCHIVE, rig["env"], "store", str(rig["backups"] / f"kb-{tonight}.sql.zst"))
    assert proc.returncode == 0, proc.stderr
    assert (rig["archive"] / f"kb-{nights[1]}.sql.zst").exists(), "the missed night is caught up"


def test_store_refuses_impossible_or_future_dates(tmp_path):
    rig = _rig(tmp_path)
    future = (dt.datetime.now(dt.UTC).date() + dt.timedelta(days=5)).isoformat()
    for name in ("kb-2026-02-30.sql.zst", f"kb-{future}.sql.zst"):
        src = tmp_path / name
        src.write_text("x")
        proc = _run(ARCHIVE, rig["env"], "store", str(src))
        assert proc.returncode == 1 and "not a real night" in proc.stderr, name
    assert not list(rig["archive"].glob("kb-*"))


def test_a_zero_or_bad_timeout_never_removes_the_bound(tmp_path):
    rig = _rig(tmp_path, extra_env="KB_ARCHIVE_TIMEOUT=0\n")
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 0, proc.stderr
    assert "is not a whole number >= 1; using 900" in proc.stderr


def test_the_no_archive_flag_skips_the_tier(tmp_path):
    rig = _rig(tmp_path)
    proc = _run(BACKUP, rig["env"], "--no-archive")
    assert proc.returncode == 0, proc.stderr
    assert not rig["archive"].exists()


def test_the_post_drain_backup_skips_the_archive_and_the_push():
    text = (REPO / "systemd" / "kb-consolidate.service").read_text()
    posts = [ln for ln in text.splitlines() if ln.startswith("ExecStartPost=")]
    assert posts == ["ExecStartPost=%h/kb/repo/scripts/backup.sh --no-archive --local-only"]


# ------------------------------------------------ final-check fixes (2026-11-29)


def test_an_archive_side_catch_up_failure_fails_the_run_after_storing_tonight(tmp_path):
    """A good older night that cannot be WRITTEN (disk full, I/O error) must page:
    it would otherwise age out of the local backups unarchived."""
    rig = _rig(tmp_path)
    nights = _local_nights(rig, [3, 2, 1])
    _seed(rig, nights[0])
    tonight = nights[-1]
    bindir = Path(rig["env"]["PATH"].split(os.pathsep)[0])
    _stub(
        bindir,
        "cp",
        f'case "$3" in *{tonight}*) exec /usr/bin/cp "$@";; '
        '*) echo "cp: No space left on device" >&2; exit 1;; esac',
    )
    proc = _run(
        ARCHIVE,
        rig["env"],
        "store",
        str(rig["backups"] / f"kb-{tonight}.sql.zst"),
        str(rig["backups"] / f"kb-raw-{tonight}.tar.zst"),
    )
    assert proc.returncode == 1
    assert "could not be written to the archive" in proc.stderr
    arch = rig["archive"]
    assert (arch / f"kb-{tonight}.sql.zst").exists() and (
        arch / f"kb-raw-{tonight}.tar.zst"
    ).exists()
    assert not list(arch.glob(".*.tmp"))


def test_a_second_store_on_the_same_date_copies_nothing(tmp_path):
    rig = _rig(tmp_path, extra_env="KB_ARCHIVE_KEEP_DAILY=7\nKB_ARCHIVE_KEEP_WEEKLY=0\n")
    nights = _local_nights(rig, list(range(13, -1, -1)))
    seed = [str(p) for p in sorted(rig["backups"].glob("kb-*.zst"))]
    assert _run(ARCHIVE, rig["env"], "store", *seed).returncode == 0
    tonight = nights[-1]
    for _ in range(2):  # e.g. the boot-path run, then the nightly, on one UTC date
        proc = _run(ARCHIVE, rig["env"], "store", str(rig["backups"] / f"kb-{tonight}.sql.zst"))
        assert proc.returncode == 0, proc.stderr
        assert "catch-up: stored" not in proc.stderr, "nothing the prune removed is copied again"


def test_prune_gives_a_future_dated_name_no_slot(tmp_path):
    rig = _rig(tmp_path)
    arch = rig["archive"]
    arch.mkdir(mode=0o700)
    today = dt.datetime.now(dt.UTC).date()
    dates = [today - dt.timedelta(days=a) for a in range(40)]
    for d in dates:
        (arch / f"kb-{d}.sql.zst").write_text("dump")
    (arch / "kb-2099-01-01.sql.zst").write_text("clock was ahead")
    assert _run(ARCHIVE, rig["env"], "prune").returncode == 0
    kept = {p.name for p in arch.glob("kb-2*.sql.zst")}
    want = {f"kb-{d}.sql.zst" for d in _oracle(dates, 30, 52)} | {"kb-2099-01-01.sql.zst"}
    assert kept == want, "exactly 30 real nights keep their daily slots"


def test_a_fresh_archive_takes_every_local_night_including_old_mondays(tmp_path):
    rig = _rig(tmp_path)
    nights = _local_nights(rig, [56, 42, 35, 20, 2, 1, 0])
    tonight = nights[-1]
    proc = _run(
        ARCHIVE,
        rig["env"],
        "store",
        str(rig["backups"] / f"kb-{tonight}.sql.zst"),
        str(rig["backups"] / f"kb-raw-{tonight}.tar.zst"),
    )
    assert proc.returncode == 0, proc.stderr
    for d in nights:
        assert (rig["archive"] / f"kb-{d}.sql.zst").exists(), d
        assert (rig["archive"] / f"kb-raw-{d}.tar.zst").exists(), d


def test_a_catch_up_copy_cut_off_by_the_bound_leaves_no_temp(tmp_path):
    rig = _rig(tmp_path, extra_env="KB_ARCHIVE_TIMEOUT=3\n")
    nights = _local_nights(rig, [3, 2, 1, 0])
    _seed(rig, nights[0])
    tonight = nights[-1]
    bindir = Path(rig["env"]["PATH"].split(os.pathsep)[0])
    _stub(
        bindir,
        "cp",
        f'/usr/bin/cp "$@"; case "$3" in *{tonight}*) ;; *) exec sleep 60;; esac',
    )
    hold = rig["backups"] / "hold"
    hold.mkdir(exist_ok=True)
    for p in rig["backups"].glob(f"kb-*{tonight}*"):  # backup.sh makes tonight's own
        p.rename(hold / p.name)
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 1 and "ARCHIVE COPY FAILED" in proc.stderr
    assert not list(rig["archive"].glob(".*.tmp")), "a cut-off catch-up copy leaves no temp"


@pytest.mark.parametrize("which", ["tonight", "catch-up"])
def test_a_copy_that_outlives_the_signal_leaves_no_temp(tmp_path, which):
    """The signal of the time bound reaches the script before it reaches cp. On a busy machine cp
    then wrote its temp file after the script had tidied up, and it lay on the disk for good."""
    rig = _rig(tmp_path)
    tonight = _local_nights(rig, [1, 0])[-1]
    begun, ended = tmp_path / "begun", tmp_path / "ended"
    quick, slow = ("nothing", tonight) if which == "tonight" else (tonight, "kb-")
    _stub(
        Path(rig["env"]["PATH"].split(os.pathsep)[0]),
        "cp",
        f'case "$3" in *{quick}*) exec /usr/bin/cp "$@";; *{slow}*) ;; esac\n'
        f'trap "" TERM; touch {begun}; sleep 3; /usr/bin/cp "$@"; touch {ended}',
    )
    dump = str(rig["backups"] / f"kb-{tonight}.sql.zst")
    command = ["timeout", "2", "bash", str(ARCHIVE), "store", dump]
    proc = subprocess.run(command, env=rig["env"], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 124, proc.stderr
    for _ in range(100):
        if ended.exists() or not begun.exists():
            break
        time.sleep(0.1)
    assert not list(rig["archive"].glob(".*.tmp"))


# The shape of an age file (version line, "--- " MAC line, nonce + one sealed chunk).
FAKE_AGE = b"age-encryption.org/v1\n-> X25519 c3R1Yg\nc3R1Yg\n--- c3R1Yg\n" + b"\0" * 32


def test_settings_store_and_independent_retention(tmp_path):
    rig = _rig(tmp_path, extra_env="KB_ARCHIVE_KEEP_DAILY=1\nKB_ARCHIVE_KEEP_WEEKLY=1\n")
    first = rig["backups"] / "kb-secrets-2026-11-28.tar.age"
    first.write_bytes(FAKE_AGE)
    proc = _run(ARCHIVE, rig["env"], "store", str(first))
    assert proc.returncode == 0, proc.stderr
    assert (rig["archive"] / first.name).read_bytes() == first.read_bytes()
    for day in range(1, 29):
        (rig["archive"] / f"kb-secrets-2026-11-{day:02}.tar.age").write_bytes(b"cipher")
    other = rig["archive"] / "kb-2026-11-28.sql.zst"
    other.write_bytes(b"dump")
    proc = _run(ARCHIVE, rig["env"], "prune")
    assert proc.returncode == 0, proc.stderr
    assert len(list(rig["archive"].glob("kb-secrets-*.tar.age"))) < 28
    assert other.exists()


def test_settings_catch_up_checks_header(tmp_path):
    rig = _rig(tmp_path)
    good = rig["backups"] / "kb-secrets-2026-11-27.tar.age"
    bad = rig["backups"] / "kb-secrets-2026-11-26.tar.age"
    good.write_bytes(FAKE_AGE)
    bad.write_bytes(b"age-encryption.org/v1\n")  # cut right after the version line
    current = rig["backups"] / "kb-secrets-2026-11-28.tar.age"
    current.write_bytes(FAKE_AGE + b"current")
    proc = _run(ARCHIVE, rig["env"], "store", str(current))
    assert proc.returncode == 0, proc.stderr
    assert (rig["archive"] / good.name).read_bytes() == good.read_bytes()
    assert not (rig["archive"] / bad.name).exists()
    assert "not a whole age file" in proc.stderr


def test_settings_recipient_only_from_host_env(tmp_path):
    recipient = "age1" + "a" * 58
    web_recipient = "age1" + "b" * 58
    rig = _rig(tmp_path, extra_env=f"KB_SECRETS_RECIPIENT={recipient}\n")
    web = tmp_path / "web.env"
    web.write_text(f"KB_SECRETS_RECIPIENT={web_recipient}\nKB_AGE_RECIPIENT={web_recipient}\n")
    with rig["envfile"].open("a") as envfile:
        # The bundle reads only files beside the settings file: here, that file itself.
        envfile.write(f"KB_OFFSITE_CONF={web}\nKB_SETTINGS_BACKUP_PATHS={rig['envfile'].name}\n")
    age = tmp_path / "bin" / "age"
    age.write_text(f'#!/usr/bin/env bash\nprintf "%s" "$2" > "{tmp_path / "recipient"}"\ncat\n')
    age.chmod(0o755)
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "recipient").read_text() == recipient
    assert list(rig["backups"].glob("kb-secrets-*.tar.age"))


def test_the_list_of_the_settings_copy_reaches_the_archive(tmp_path):
    """age writes its last chunk after the list of contents is closed. By that age the archive
    took the list for one of an earlier run and left it behind, every night."""
    rig = _rig(tmp_path, extra_env=f"KB_SECRETS_RECIPIENT={'age1' + 'a' * 58}\n")
    with rig["envfile"].open("a") as envfile:
        envfile.write(f"KB_SETTINGS_BACKUP_PATHS={rig['envfile'].name}\n")
    _stub(tmp_path / "bin", "age", "cat; sleep 0.2; printf tail")
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 0, proc.stderr
    (local,) = rig["backups"].glob("kb-secrets-*.members")
    (kept,) = rig["archive"].glob("kb-secrets-*.members")
    assert kept.read_bytes() == local.read_bytes()


@pytest.mark.parametrize("value", ["", "invalid"])
def test_missing_or_invalid_settings_recipient_warns_and_keeps_dump(tmp_path, value):
    rig = _rig(tmp_path, extra_env=f"KB_SECRETS_RECIPIENT={value}\n")
    rig["env"]["KB_SECRETS_RECIPIENT"] = "age1" + "a" * 58
    proc = _run(BACKUP, rig["env"], "--local-only")
    assert proc.returncode == 0, proc.stderr
    assert len([line for line in proc.stderr.splitlines() if "KB_SECRETS_RECIPIENT" in line]) == 1
    assert list(rig["backups"].glob("kb-*.sql.zst"))
    assert not list(rig["backups"].glob("kb-secrets-*.tar.age"))


@pytest.mark.parametrize("source", ["host", "web"])
def test_backup_rejects_invalid_final_retention_before_offsite(tmp_path, source):
    rig = _rig(tmp_path, offsite=True, extra_env="KB_RCLONE_REMOTE=example:backup\n")
    if source == "host":
        with rig["envfile"].open("a") as envfile:
            envfile.write("KB_OFFSITE_KEEP=0\n")
    else:
        web = tmp_path / "web.env"
        web.write_text("KB_OFFSITE_KEEP=invalid\n")
        with rig["envfile"].open("a") as envfile:
            envfile.write(f"KB_OFFSITE_CONF={web}\n")
    marker = tmp_path / "rclone-called"
    _stub(tmp_path / "bin", "rclone", f'touch "{marker}"')
    proc = _run(BACKUP, rig["env"])
    assert proc.returncode != 0 and "KB_OFFSITE_KEEP" in proc.stderr
    assert not marker.exists()
    # a bad offsite setting fails only the offsite leg: tonight's local dump is kept
    assert list(rig["backups"].glob("kb-*.sql.zst"))


# --------------------------------------------- the status file after a second run

POST_PASS = ("--no-archive", "--local-only")  # what kb-consolidate.service passes


def _status(rig: dict) -> tuple[Path, dict]:
    path = Path(rig["env"]["HOME"]) / "kb/state/backup-last.json"
    return path, json.loads(path.read_text())


def test_the_backup_after_the_pass_keeps_the_nights_copies_in_the_status(tmp_path):
    """The 00:30 run archived the night, and its push failed (no key in this rig). The
    second run does neither: what the morning push shows must still be the 00:30 result."""
    rig = _rig(tmp_path, offsite=True)
    assert _run(BACKUP, rig["env"]).returncode == 1
    _, night = _status(rig)
    assert (night["archive"]["state"], night["offsite"]["state"]) == ("ok", "failed")
    assert _run(BACKUP, rig["env"], *POST_PASS).returncode == 0
    _, after = _status(rig)
    assert after["mode"] == "local-only+no-archive" and after["result"] == "ok"
    assert after["archive"] == night["archive"] and after["offsite"] == night["offsite"]
    assert after["last_dump_at"] > night["last_dump_at"], "the dump is this run's own"


def test_a_good_push_survives_the_second_run_and_reads_the_same_in_the_push(tmp_path):
    from kbworker.digest_backup_lines import backup_alert_lines, backup_fact_lines

    rig = _rig(tmp_path, offsite=True)
    _run(BACKUP, rig["env"], *POST_PASS)
    path, record = _status(rig)
    assert record["offsite"] == {"state": "skipped", "seconds": 0}, "nothing known, nothing claimed"
    pushed = record["ended_at"]
    record["offsite"] = record["archive"] = {"state": "ok", "seconds": 60}
    record["last_offsite_at"] = pushed  # written before the results carried their time
    path.write_text(json.dumps(record))
    for _ in range(2):
        assert _run(BACKUP, rig["env"], *POST_PASS).returncode == 0
    _, after = _status(rig)
    assert after["offsite"] == after["archive"] == {"state": "ok", "seconds": 60, "at": pushed}
    assert after["last_offsite_at"] == pushed
    (line,) = backup_fact_lines({"backup": after})
    assert "archive ok, offsite ok" in line and "skipped" not in line.replace(
        "settings skipped", ""
    )
    assert not [a for a in backup_alert_lines({"backup": after}) if "offsite" in a]


def test_a_result_is_not_kept_for_a_copy_that_no_longer_exists_there(tmp_path):
    """A leg that was switched off, or that now goes elsewhere, has no result to keep."""
    rig = _rig(tmp_path, offsite=True)
    _run(BACKUP, rig["env"])
    env_text = rig["envfile"].read_text()
    rig["envfile"].write_text(env_text + "KB_RCLONE_REMOTE=acme:other\nKB_ARCHIVE_DIR=\n")
    assert _run(BACKUP, rig["env"], *POST_PASS).returncode == 0
    _, moved = _status(rig)
    assert moved["offsite"]["state"] == "skipped" and moved["archive"]["state"] == "skipped"
