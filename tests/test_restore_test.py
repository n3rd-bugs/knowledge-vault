"""restore_test.sh (review #8 H12): local-calendar month parity and the drill-mode
visibility line.

The monthly drill fires 04:30 PKT on the 1st — 23:30 UTC on the LAST day of the
previous month — so `date -u +%m` read August on Sep 1 and demanded --offsite
('even month wanted --offsite but KB_AGE_IDENTITY is absent'). The month is now
the LOCAL calendar's, and every drill prints one visibility line so a local
fallback can never pass for an offsite proof (KB 28833: the 10-01 drill must run
with the identity supplied).

Runs the script's --dry-run path hermetically: KB_ENV_FILE points at a test env
(never the repo .env), KB_DRILL_MONTH pins the month, and a `docker` stub on PATH
fails loudly if the dry-run ever reaches it.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "restore_test.sh"


def _rig(tmp_path: Path, *, identity: bool = False, month: str = "09") -> dict[str, str]:
    home, bindir = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(
        '#!/usr/bin/env bash\necho "docker stub: a dry-run must never reach docker: $*" >&2\n'
        "exit 9\n"
    )
    docker.chmod(0o755)
    lines = [f"KB_BACKUPS={tmp_path / 'backups'}"]
    if identity:
        key = tmp_path / "age-identity.txt"
        key.write_text("AGE-SECRET-KEY-TESTSTUB\n")
        lines.append(f"KB_AGE_IDENTITY={key}")
    (tmp_path / "test.env").write_text("\n".join(lines) + "\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("KB_")}
    env.update(
        {
            "PATH": f"{bindir}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(home),
            "KB_ENV_FILE": str(tmp_path / "test.env"),
            "KB_DRILL_MONTH": month,
        }
    )
    return env


def _run(env, *args):
    return subprocess.run(
        ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
    )


def test_the_script_parses_clean_and_is_executable():
    assert os.access(SCRIPT, os.X_OK), "systemd ExecStart needs +x"
    proc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_an_odd_month_auto_drill_is_local(tmp_path):
    proc = _run(_rig(tmp_path, month="09"), "--auto", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "restore_test: drill mode=local identity=absent month=09" in proc.stdout
    assert "even month wanted" not in proc.stdout
    assert "docker stub" not in proc.stderr, "a dry-run must stop before docker"


def test_an_even_month_without_the_identity_falls_back_to_local_and_says_so(tmp_path):
    proc = _run(_rig(tmp_path, month="08"), "--auto", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "even month wanted --offsite but KB_AGE_IDENTITY is absent" in proc.stdout
    assert "drill mode=local identity=absent month=08" in proc.stdout


def test_an_even_month_with_the_identity_drills_offsite(tmp_path):
    proc = _run(_rig(tmp_path, month="08", identity=True), "--auto", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "drill mode=offsite identity=present month=08" in proc.stdout
    assert "even month wanted" not in proc.stdout


def test_explicit_offsite_and_plain_local_both_print_the_visibility_line(tmp_path):
    env = _rig(tmp_path, month="09", identity=True)
    assert "drill mode=offsite identity=present" in _run(env, "--offsite", "--dry-run").stdout
    assert "drill mode=local identity=present" in _run(env, "--dry-run").stdout


def test_an_unknown_argument_is_refused(tmp_path):
    proc = _run(_rig(tmp_path), "--bogus")
    assert proc.returncode == 2 and "usage" in proc.stderr


def test_a_malformed_month_override_falls_back_to_the_clock(tmp_path):
    proc = _run(_rig(tmp_path, month="nope"), "--auto", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "month=nope" not in proc.stdout and "drill mode=" in proc.stdout


def test_the_month_is_the_local_calendars():
    body = "\n".join(ln for ln in SCRIPT.read_text().splitlines() if not ln.strip().startswith("#"))
    assert "date -u +%m" not in body, "UTC month is off by one at 04:30 PKT on the 1st"
    assert 'DRILL_MONTH="${KB_DRILL_MONTH:-$(date +%m)}"' in body
    assert body.index("drill mode=") < body.index("docker run"), "visibility line comes first"


def _age_shape_ok(path: Path, script: Path = SCRIPT) -> bool:
    """Run the script's own age_shape_ok on ``path`` (the drill itself needs docker)."""
    body = script.read_text()
    start = body.index("age_shape_ok() {")
    func = body[start : body.index("\n}\n", start) + 3]
    proc = subprocess.run(
        ["bash", "-c", func + 'age_shape_ok "$1"', "check", str(path)], capture_output=True
    )
    return proc.returncode == 0


FAKE_HEADER = b"age-encryption.org/v1\n-> X25519 c3R1Yg\nc3R1Yg\n--- c3R1Yg\n"


def test_the_settings_backup_shape_check(tmp_path):
    """Codex review 2026-12-22: a file cut short after its first line passed a
    header-only check, so the drill now wants the MAC line and a payload too."""
    f = tmp_path / "kb-secrets-2026-07-18.tar.age"
    for data, ok in (
        (FAKE_HEADER + b"\0" * 32, True),
        (FAKE_HEADER + b"\0" * 31, False),  # less than a nonce and one sealed chunk
        (b"age-encryption.org/v1\n", False),  # cut right after the version line
        (b"age-encryption.org/v1\n-> X25519 c3R1Yg\nc3R1Yg\n", False),  # no MAC line
        (b"invalid\n" + b"\0" * 64, False),
        (b"", False),
    ):
        f.write_bytes(data)
        assert _age_shape_ok(f) is ok, data


def test_the_shape_check_is_the_same_in_the_archive_tier():
    archive = REPO / "scripts" / "archive.sh"
    one, two = SCRIPT.read_text(), archive.read_text()

    def func(body: str) -> str:
        start = body.index("age_shape_ok() {")
        return body[start : body.index("\n}\n", start)]

    assert func(one) == func(two)


def test_the_settings_check_runs_after_the_dump_drill():
    """Codex review 2026-12-22: checked first, a bad LOCAL settings file stopped an
    --offsite drill before it fetched the dump."""
    body = SCRIPT.read_text()
    assert body.rindex('age_shape_ok "${SECRETS_NEWEST}"') > body.rindex("restore_test: PASS")


def test_a_real_age_file_passes_the_shape_check(tmp_path):
    import shutil

    import pytest

    if not shutil.which("age") or not shutil.which("age-keygen"):
        pytest.skip("real age/age-keygen unavailable")
    key = tmp_path / "id"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    rcpt = subprocess.check_output(["age-keygen", "-y", str(key)], text=True).strip()
    out = tmp_path / "kb-secrets-2026-07-18.tar.age"
    # a tar of .env is at least one 10 KiB block, so the payload is never tiny
    subprocess.run(["age", "-r", rcpt, "-o", str(out)], input=b"KB_X=1\n" * 1500, check=True)
    assert _age_shape_ok(out)
    out.write_bytes(out.read_bytes()[:-20])  # cut inside the payload: only the key can tell
    assert _age_shape_ok(out)


def test_failed_drill_records_status_without_dump_contents(tmp_path):
    import json

    env = _rig(tmp_path)
    proc = _run(env)
    assert proc.returncode != 0
    status = json.loads((tmp_path / "home/kb/state/restore-drill.json").read_text())
    assert status["result"] == "failed"
    assert status["mode"] == "local"
    assert status["identity"] == "absent"
    assert status["dump"] == ""
    assert status["settings_shape"] == "not_checked"


def test_drill_fails_when_existing_settings_member_is_missing(tmp_path):
    import json

    env = _rig(tmp_path)
    backups = tmp_path / "backups"
    backups.mkdir()
    dump = backups / "kb-2026-07-18.sql.zst"
    dump.write_text("invented dump")
    Path(f"{dump}.counts").write_text("items=0\nchunks=0\nrelations=0\nchunks_null_embedding=0\n")
    (backups / "kb-secrets-2026-07-18.tar.age").write_bytes(FAKE_HEADER + b"x" * 32)
    (backups / "kb-secrets-2026-07-18.members").write_text("1\tunrelated.txt\n")
    with (tmp_path / "test.env").open("a") as stream:
        stream.write('KB_SETTINGS_BACKUP_PATHS="settings-member.txt"\n')
    (tmp_path / "settings-member.txt").write_text("invented")
    docker = tmp_path / "bin/docker"
    docker.write_text(
        '#!/bin/sh\ncase "$*" in *"SELECT count"*) echo 0;; "exec -i "*) cat >/dev/null;; esac\n'
        "exit 0\n"
    )
    zstd = tmp_path / "bin/zstd"
    zstd.write_text('#!/bin/sh\ncat "$2"\n')
    zstd.chmod(0o755)
    proc = _run(env)
    assert proc.returncode != 0
    assert "missing settings member: settings-member.txt" in proc.stderr
    status = json.loads((tmp_path / "home/kb/state/restore-drill.json").read_text())
    assert status["settings_members"] == "failed"
