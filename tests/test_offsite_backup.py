"""Encrypted offsite backups (PLAN.md §6d): age encrypt -> rclone push -> fetch.

Runs WITHOUT credentials, network, docker, or the live DB:

- KB_RCLONE_REMOTE points at a temp directory (rclone's local backend semantics);
- when age/rclone are not installed, recording STUBS are injected through the
  scripts' KB_AGE_BIN / KB_RCLONE_BIN seams (the stub "encryption" is a
  reversible base64 wrap so round-trip plumbing is still proven byte-for-byte);
- the real-crypto round-trip test SKIPs loudly when age/age-keygen are missing;
- KB_ENV_FILE=/dev/null and stripping inherited KB_* keep every run hermetic —
  the repo's real .env is never read, no real key or remote is ever touched.

Only synthetic dump bytes are used; scripts/backup.sh itself (docker pg_dump)
is exercised via `bash -n` + static guard checks, never against the live DB.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
OFFSITE = REPO / "scripts" / "offsite.sh"
BACKUP = REPO / "scripts" / "backup.sh"
RESTORE = REPO / "scripts" / "restore_test.sh"
INSTALL = REPO / "scripts" / "install_systemd.sh"

HAVE = {tool: shutil.which(tool) is not None for tool in ("age", "age-keygen", "rclone")}

# High-entropy marker: if these raw bytes ever show up on the "remote", the
# plaintext leaked. (Both real age ciphertext and the stub's base64 wrap
# guarantee the raw byte sequence cannot appear in the encrypted artifact.)
MARKER = b"KB-PLAINTEXT-MARKER-8d1f4c0a"
STUB_RECIPIENT = "age1stubrecipient000000000000000000000000000000000000000000000"

STUB_AGE = """#!/usr/bin/env bash
set -euo pipefail
printf 'age %s\\n' "$*" >> "${STUB_LOG}"
mode=enc recip="" ident="" out="" inp=""
while (( $# )); do
  case "$1" in
    -d) mode=dec; shift ;;
    -r) recip="$2"; shift 2 ;;
    -i) ident="$2"; shift 2 ;;
    -o) out="$2"; shift 2 ;;
    *) inp="$1"; shift ;;
  esac
done
if [[ "${mode}" == enc ]]; then
  { printf 'AGESTUB %s\\n' "${recip}"; base64 "${inp}"; } > "${out}"
else
  want="$(awk 'NR==1 {print $2}' "${ident}")"
  have="$(awk 'NR==1 {print $2}' "${inp}")"
  if [[ -z "${want}" || "${have}" != "${want}" ]]; then
    echo "stub age: wrong identity" >&2; exit 1
  fi
  tail -n +2 "${inp}" | base64 -d > "${out}"
fi
"""

STUB_RCLONE = """#!/usr/bin/env bash
set -euo pipefail
printf 'rclone %s\\n' "$*" >> "${STUB_LOG}"
cmd="$1"; shift
if [[ "${STUB_FAIL_CMD:-}" == "${cmd}" ]]; then
  echo "stub rclone: injected failure for ${cmd}" >&2; exit 1
fi
args=()
for a in "$@"; do [[ "$a" == --* ]] || args+=("$a"); done
case "${cmd}" in
  copy)       mkdir -p "${args[1]}"; cp "${args[0]}" "${args[1]}/" ;;
  lsf)        ls -1 "${args[0]}" 2>/dev/null || true ;;
  deletefile) rm -f "${args[0]}" ;;
  *)          echo "stub rclone: unsupported ${cmd}" >&2; exit 9 ;;
esac
"""


def _write_stub(bindir: Path, name: str, body: str) -> Path:
    path = bindir / name
    path.write_text(body)
    path.chmod(0o755)
    return path


def _crypto(tmp_path: Path) -> dict:
    """age setup: real keypair when installed, else the reversible stub."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    if HAVE["age"] and HAVE["age-keygen"]:
        ident = tmp_path / "age-test.key"
        res = subprocess.run(
            ["age-keygen", "-o", str(ident)], capture_output=True, text=True, check=True
        )
        # age-keygen prints "Public key: age1..." on stderr.
        recip = res.stderr.strip().split()[-1]
        return {"mode": "real", "env": {}, "recipient": recip, "identity": ident}
    _write_stub(bindir, "age", STUB_AGE)
    ident = tmp_path / "age-stub.key"
    ident.write_text(f"AGE-SECRET-KEY-STUB {STUB_RECIPIENT}\n")
    return {
        "mode": "stub",
        "env": {"KB_AGE_BIN": str(bindir / "age")},
        "recipient": STUB_RECIPIENT,
        "identity": ident,
    }


def _transport(tmp_path: Path) -> dict:
    """rclone setup: the real binary against a plain local path, else the stub."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    if HAVE["rclone"]:
        return {"mode": "real", "env": {}}
    _write_stub(bindir, "rclone", STUB_RCLONE)
    return {"mode": "stub", "env": {"KB_RCLONE_BIN": str(bindir / "rclone")}}


def _run_offsite(args: list[str], overrides: dict, tmp_path: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("KB_")}
    env["KB_ENV_FILE"] = "/dev/null"  # never read the repo's real .env
    # Isolate from the HOST's web-written backup config/creds too: the scripts now
    # overlay ~/kb/webconf/offsite.env + rclone/ by DEFAULT (not an env var, so the
    # KB_* strip above doesn't cover them). Point at a non-file / empty dir so a
    # populated real webconf can never leak into a hermetic run.
    env["KB_OFFSITE_CONF"] = "/dev/null"  # not a regular file -> the parser skips it
    env["KB_RCLONE_CONF_DIR"] = str(tmp_path / "no-rclone")  # absent -> no RCLONE_CONFIG export
    env.setdefault("STUB_LOG", str(tmp_path / "stub.log"))
    env.update(overrides)
    return subprocess.run(
        ["bash", str(OFFSITE), *args], capture_output=True, text=True, env=env, timeout=60
    )


def _setup(tmp_path: Path) -> tuple[Path, Path, dict, dict]:
    """Synthetic dump + fake remote dir + tool setups + a ready env dict."""
    dump = tmp_path / "kb-2026-07-18.sql.zst"
    dump.write_bytes(MARKER + os.urandom(4096))
    remote = tmp_path / "remote"
    remote.mkdir()
    crypto, transport = _crypto(tmp_path), _transport(tmp_path)
    env = {
        "KB_OFFSITE_ENABLED": "true",
        "KB_RCLONE_REMOTE": str(remote),
        "KB_AGE_RECIPIENT": crypto["recipient"],
        "KB_AGE_IDENTITY": str(crypto["identity"]),
        "KB_OFFSITE_KEEP": "30",
        **crypto["env"],
        **transport["env"],
    }
    return dump, remote, crypto, env


def test_binary_presence_report():
    """Always passes; documents what the rest of the suite could exercise."""
    lines = [f"  {tool}: {'PRESENT' if ok else 'ABSENT'}" for tool, ok in HAVE.items()]
    mode = (
        "real age+rclone"
        if HAVE["age"] and HAVE["rclone"]
        else "STUBS via KB_AGE_BIN/KB_RCLONE_BIN seams"
    )
    print("\noffsite tool availability:\n" + "\n".join(lines), file=sys.stderr)
    print(f"  => flow tests run with: {mode}", file=sys.stderr)
    if not (HAVE["age"] and HAVE["age-keygen"]):
        print("  => SKIP: real-crypto round-trip NOT exercised (age missing)", file=sys.stderr)


def test_push_encrypts_before_copy_and_no_plaintext_leaves(tmp_path):
    dump, remote, crypto, env = _setup(tmp_path)
    before = dump.read_bytes()

    res = _run_offsite(["push", str(dump)], env, tmp_path)
    assert res.returncode == 0, res.stderr

    # Exactly one object remote-side, and it is the .age ciphertext.
    objs = sorted(p.name for p in remote.iterdir())
    assert objs == ["kb-2026-07-18.sql.zst.age"]
    cipher = (remote / objs[0]).read_bytes()
    assert MARKER not in cipher, "plaintext marker leaked to the remote"
    assert cipher != before
    header = b"age-encryption.org" if crypto["mode"] == "real" else b"AGESTUB"
    assert cipher.startswith(header)

    # Local dump untouched; no bare plaintext .sql.zst remote-side.
    assert dump.read_bytes() == before
    assert not any(p.name.endswith(".sql.zst") for p in remote.iterdir())

    # With stubs the recorded log proves ordering: encrypt BEFORE copy, and the
    # copy source is the .age artifact (never the plaintext dump path).
    if crypto["mode"] == "stub":
        log = (tmp_path / "stub.log").read_text().splitlines()
        age_i = next(i for i, ln in enumerate(log) if ln.startswith("age "))
        cp_i = next(i for i, ln in enumerate(log) if ln.startswith("rclone copy "))
        assert age_i < cp_i
        assert f"-r {crypto['recipient']}" in log[age_i]
        copy_src = log[cp_i].split()[2]
        assert copy_src.endswith(".sql.zst.age")
        assert copy_src != str(dump)
        assert not any(str(dump) in ln for ln in log if ln.startswith("rclone "))


def test_push_prunes_remote_to_offsite_keep(tmp_path):
    dump, remote, _, env = _setup(tmp_path)
    for day in ("01", "02", "03", "04", "05"):
        (remote / f"kb-2026-06-{day}.sql.zst.age").write_bytes(b"old")
    (remote / "unrelated.txt").write_bytes(b"keep me")  # never touched by prune
    env["KB_OFFSITE_KEEP"] = "3"

    res = _run_offsite(["push", str(dump)], env, tmp_path)
    assert res.returncode == 0, res.stderr

    objs = sorted(p.name for p in remote.iterdir())
    assert objs == [
        "kb-2026-06-04.sql.zst.age",
        "kb-2026-06-05.sql.zst.age",
        "kb-2026-07-18.sql.zst.age",
        "unrelated.txt",
    ]


def test_raw_archive_pushes_and_prunes_as_its_own_family(tmp_path):
    """The kb-raw-*.tar.zst archive rides the same encrypt+push path and prunes
    INDEPENDENTLY of the dump family — neither evicts the other (backup gap fix
    2026-07-19)."""
    dump, remote, _, env = _setup(tmp_path)
    raw = tmp_path / "kb-raw-2026-07-18.tar.zst"
    raw.write_bytes(MARKER + os.urandom(2048))
    # Pre-seed both families near the retention limit.
    for day in ("01", "02", "03"):
        (remote / f"kb-2026-06-{day}.sql.zst.age").write_bytes(b"old-dump")
        (remote / f"kb-raw-2026-06-{day}.tar.zst.age").write_bytes(b"old-raw")
    env["KB_OFFSITE_KEEP"] = "2"

    assert _run_offsite(["push", str(dump)], env, tmp_path).returncode == 0
    assert _run_offsite(["push", str(raw)], env, tmp_path).returncode == 0

    objs = sorted(p.name for p in remote.iterdir())
    # Each family independently kept to its 2 newest; the other family untouched.
    assert objs == [
        "kb-2026-06-03.sql.zst.age",
        "kb-2026-07-18.sql.zst.age",
        "kb-raw-2026-06-03.tar.zst.age",
        "kb-raw-2026-07-18.tar.zst.age",
    ], objs


@pytest.mark.parametrize("keep", [1, 2])
def test_two_nights_without_settings_keep_the_newest_complete_night(tmp_path, keep):
    _, remote, _, env = _setup(tmp_path)
    env["KB_OFFSITE_KEEP"] = str(keep)
    for day in ("23", "24", "25", "26", "27"):
        names = [f"kb-2026-12-{day}.sql.zst.age", f"kb-raw-2026-12-{day}.tar.zst.age"]
        if day not in ("25", "26"):
            names.append(f"kb-secrets-2026-12-{day}.tar.age")
        for name in names:
            copy = tmp_path / name
            copy.write_bytes(b"encrypted")
            pushed = _run_offsite(["push", str(copy)], env, tmp_path)
            assert pushed.returncode == 0, pushed.stderr

        if day == "26":
            assert len(list(remote.glob("*-24.*"))) == 3
            assert len(list(remote.iterdir())) == 3 * keep + 2

    assert len(list(remote.glob("*-27.*"))) == 3
    assert len(list(remote.iterdir())) == 3 * keep


def test_fetch_raw_selects_the_raw_family(tmp_path):
    """`fetch <dest> raw` pulls the newest raw archive; the default stays the dump."""
    dump, remote, crypto, env = _setup(tmp_path)
    raw = tmp_path / "kb-raw-2026-07-18.tar.zst"
    raw.write_bytes(MARKER + os.urandom(2048))
    assert _run_offsite(["push", str(dump)], env, tmp_path).returncode == 0
    assert _run_offsite(["push", str(raw)], env, tmp_path).returncode == 0

    dest = tmp_path / "restore"
    dest.mkdir()
    res = _run_offsite(["fetch", str(dest), "raw"], env, tmp_path)
    assert res.returncode == 0, res.stderr
    out = Path(res.stdout.strip())
    assert out.name == "kb-raw-2026-07-18.tar.zst"
    assert out.read_bytes() == raw.read_bytes()

    # default (dump) unaffected
    res2 = _run_offsite(["fetch", str(dest), "dump"], env, tmp_path)
    assert Path(res2.stdout.strip()).name == "kb-2026-07-18.sql.zst"


def test_fetch_roundtrip_byte_identical(tmp_path):
    dump, _, crypto, env = _setup(tmp_path)
    assert _run_offsite(["push", str(dump)], env, tmp_path).returncode == 0

    dest = tmp_path / "restore"
    dest.mkdir()
    res = _run_offsite(["fetch", str(dest)], env, tmp_path)
    assert res.returncode == 0, res.stderr

    out = Path(res.stdout.strip())  # decrypted path is the ONLY stdout line
    assert out.name == "kb-2026-07-18.sql.zst"
    assert out.read_bytes() == dump.read_bytes(), "round-trip not byte-identical"
    if crypto["mode"] == "stub":
        print("NOTE: round-trip proven via stub (age absent) — plumbing only", file=sys.stderr)


def test_fetch_with_wrong_identity_fails(tmp_path):
    dump, _, crypto, env = _setup(tmp_path)
    assert _run_offsite(["push", str(dump)], env, tmp_path).returncode == 0

    wrong = tmp_path / "wrong.key"
    if crypto["mode"] == "real":
        subprocess.run(["age-keygen", "-o", str(wrong)], capture_output=True, check=True)
    else:
        wrong.write_text("AGE-SECRET-KEY-STUB age1someotherrecipient00000000000000000000000\n")
    env["KB_AGE_IDENTITY"] = str(wrong)

    dest = tmp_path / "restore"
    dest.mkdir()
    res = _run_offsite(["fetch", str(dest)], env, tmp_path)
    assert res.returncode != 0
    assert "decryption failed" in res.stderr


def test_missing_rclone_fails_loudly_but_local_dump_intact(tmp_path):
    dump, remote, _, env = _setup(tmp_path)
    before = dump.read_bytes()
    env["KB_RCLONE_BIN"] = str(tmp_path / "no-such-rclone")

    res = _run_offsite(["push", str(dump)], env, tmp_path)
    assert res.returncode != 0
    assert "rclone not found" in res.stderr
    assert dump.read_bytes() == before
    assert list(remote.iterdir()) == []


def test_copy_failure_exits_nonzero_and_leaves_local_intact(tmp_path):
    dump, remote, _, env = _setup(tmp_path)
    before = dump.read_bytes()
    if HAVE["rclone"]:
        # Real rclone: point the remote at a guaranteed-unwritable path.
        env["KB_RCLONE_REMOTE"] = "/proc/kb-no-such-remote"
    else:
        env["STUB_FAIL_CMD"] = "copy"

    res = _run_offsite(["push", str(dump)], env, tmp_path)
    assert res.returncode != 0
    assert "local backup is intact" in res.stderr
    assert dump.read_bytes() == before
    if not HAVE["rclone"]:
        assert list(remote.iterdir()) == []


@pytest.mark.parametrize("push", [True, False])
def test_a_transfer_uses_the_backup_disk_and_cleans_up_on_failure(tmp_path, push):
    dump, remote, _, env = _setup(tmp_path)
    backups, bindir = tmp_path / "backups", tmp_path / "bin"
    backups.mkdir()
    dump = dump.rename(backups / dump.name)
    (remote / f"{dump.name}.age").touch()
    old, fresh, other = (
        backups / name
        for name in (".kb-offsite.0123456789", ".kb-offsite.abcdefghij", "other.0123456789")
    )
    for folder in (old, fresh, other):
        folder.mkdir()
        (folder / "file").touch()
    for folder in (old, other):
        os.utime(folder, (1, 1))
    _write_stub(bindir, "docker", "#!/bin/sh\nexit 0\n")
    log = tmp_path / "stub.log"
    env.update(
        HOME=str(tmp_path),
        TMPDIR=str(tmp_path),
        PATH=f"{bindir}:{os.environ['PATH']}",
        KB_BACKUPS="~/backups",
        KB_ENV_FILE="/dev/null",
        STUB_LOG=str(log),
        STUB_FAIL_CMD="copy",
        KB_RCLONE_BIN=str(_write_stub(bindir, "rclone", STUB_RCLONE)),
    )
    args = [str(OFFSITE), "push", str(dump)] if push else [str(RESTORE), "--offsite"]
    done = subprocess.run(["bash", *args], env=env, capture_output=True, text=True)
    assert done.returncode == 1 and "rclone copy" in done.stderr
    copy = next(line.split() for line in log.read_text().splitlines() if "rclone copy" in line)
    stage = Path(copy[2]).parent if push else Path(copy[3])
    assert stage.parent == backups and not stage.exists()
    assert not old.exists() and fresh.exists() and other.exists()


def test_disabled_switch_is_a_noop(tmp_path):
    dump, remote, _, env = _setup(tmp_path)
    env["KB_OFFSITE_ENABLED"] = "false"
    # Binaries must not even be needed when the switch is off (additive design).
    env["KB_RCLONE_BIN"] = str(tmp_path / "absent")
    env["KB_AGE_BIN"] = str(tmp_path / "absent")

    res = _run_offsite(["push", str(dump)], env, tmp_path)
    assert res.returncode == 0, res.stderr
    assert "skipping offsite push" in res.stderr
    assert list(remote.iterdir()) == []


@pytest.mark.skipif(
    not (HAVE["age"] and HAVE["age-keygen"]),
    reason="SKIP: age/age-keygen not installed — real age crypto round-trip NOT "
    "exercised on this box (stub-based plumbing tests above still ran)",
)
def test_real_age_crypto_roundtrip(tmp_path):
    """Same flow as the stub round-trip but guaranteed to use REAL age."""
    dump, _, crypto, env = _setup(tmp_path)
    assert crypto["mode"] == "real"
    assert _run_offsite(["push", str(dump)], env, tmp_path).returncode == 0
    dest = tmp_path / "restore"
    dest.mkdir()
    res = _run_offsite(["fetch", str(dest)], env, tmp_path)
    assert res.returncode == 0, res.stderr
    assert Path(res.stdout.strip()).read_bytes() == dump.read_bytes()


def test_scripts_syntax_and_static_guards():
    for script in (OFFSITE, BACKUP, RESTORE, INSTALL):
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n {script.name}: {res.stderr}"

    # backup.sh: offsite is guarded by the switch, delegated to offsite.sh, and
    # backup.sh itself never invokes rclone/age (encryption lives in one place).
    backup = BACKUP.read_text()
    assert 'offsite.sh" push' in backup
    assert "KB_OFFSITE_ENABLED" in backup
    code_lines = [ln for ln in backup.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert not any("rclone" in ln for ln in code_lines)

    restore = RESTORE.read_text()
    assert "--offsite" in restore
    assert 'offsite.sh" fetch' in restore

    # systemd: units exist, timer is daily+persistent+jittered, install-only.
    service = (REPO / "systemd" / "kb-backup.service").read_text()
    assert "scripts/backup.sh" in service
    timer = (REPO / "systemd" / "kb-backup.timer").read_text()
    assert "Persistent=true" in timer
    assert "RandomizedDelaySec" in timer
    install = INSTALL.read_text()
    # The installer now GLOBS systemd/*.service|*.timer rather than listing each
    # unit, so a new unit can never be forgotten. Assert the mechanism plus the
    # thing that actually matters here — the backup timer is enabled, not left
    # for someone to remember (test_unit_files covers the glob's coverage).
    assert "systemd/*.service" in install and "systemd/*.timer" in install
    assert "enable --now kb-backup.timer" in install
    enable_lines = [
        ln
        for ln in install.splitlines()
        if ln.strip().startswith("systemctl") and "enable" in ln and "kb-backup" in ln
    ]
    # ENABLED, deliberately (2026-08-01). This used to assert install-only, on the
    # theory that a backup is the owner's decision to switch on. The three-week
    # review priced that theory: backup ran ONLY as ExecStartPost of the 4.5-7h
    # consolidation, so an interrupted night produced nothing — there is no dump
    # for 29 or 30 July on a box whose UPS cannot ride out a grid fluctuation.
    # A backup that depends on someone remembering to enable it has the same
    # failure mode as one that depends on the nightly finishing. The offsite leg
    # stays gated by KB_OFFSITE_ENABLED, so enabling the timer only guarantees a
    # LOCAL dump exists.
    assert enable_lines, "kb-backup.timer must be enabled by the installer"


def test_existing_age_settings_are_uploaded_unchanged_and_pruned_separately(tmp_path):
    _, remote, _, env = _setup(tmp_path)
    env["KB_OFFSITE_KEEP"] = "1"
    old = remote / "kb-secrets-2026-07-17.tar.age"
    old.write_bytes(b"old")
    other = remote / "kb-2026-07-17.sql.zst.age"
    other.write_bytes(b"dump")
    artifact = tmp_path / "kb-secrets-2026-07-18.tar.age"
    artifact.write_bytes(b"age-encryption.org/v1\nciphertext")
    env["KB_AGE_BIN"] = "/nonexistent/age"
    proc = _run_offsite(["push", str(artifact)], env, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert (remote / artifact.name).read_bytes() == artifact.read_bytes()
    assert not old.exists() and other.exists()


@pytest.mark.parametrize("bad", ["", "0", "366", "1000", "abc", "-1"])
@pytest.mark.parametrize("source", ["env", "web"])
def test_invalid_retention_never_calls_rclone(tmp_path, bad, source):
    dump, remote, _, env = _setup(tmp_path)
    old = remote / "kb-2026-07-17.sql.zst.age"
    old.write_bytes(b"old")
    if source == "env":
        env["KB_OFFSITE_KEEP"] = bad
    else:
        conf = tmp_path / "offsite.env"
        conf.write_text(f"KB_OFFSITE_KEEP={bad}\n")
        env["KB_OFFSITE_CONF"] = str(conf)
    res = _run_offsite(["push", str(dump)], env, tmp_path)
    assert res.returncode != 0 and "KB_OFFSITE_KEEP" in res.stderr
    assert list(remote.iterdir()) == [old]
    assert not (tmp_path / "stub.log").exists()


def test_prune_preserves_pushed_older_object(tmp_path):
    dump, remote, _, env = _setup(tmp_path)
    env["KB_OFFSITE_KEEP"] = "1"
    newer = remote / "kb-2026-07-19.sql.zst.age"
    newer.write_bytes(b"newer")
    res = _run_offsite(["push", str(dump)], env, tmp_path)
    assert res.returncode == 0, res.stderr
    assert (remote / (dump.name + ".age")).exists()


def test_web_drive_host_owned_config(tmp_path):
    dump = tmp_path / "kb-2026-07-18.sql.zst.age"
    dump.write_text("encrypted")
    web = tmp_path / "web"
    web.mkdir()
    oauth = tmp_path / "oauth.env"
    oauth.write_text(
        "GOOGLE_CLIENT_ID=example.apps.googleusercontent.com\nGOOGLE_CLIENT_SECRET=GOCSPX-fake-token\n"
    )
    host = tmp_path / "host"
    settings = tmp_path / "offsite.env"
    settings.write_text("KB_RCLONE_REMOTE=evil:path\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    rclone = _write_stub(bindir, "rclone", '#!/usr/bin/env bash\necho "$*" >> "$STUB_LOG"\n')
    env = {
        "KB_OFFSITE_ENABLED": "true",
        "KB_RCLONE_CONF_DIR": str(web),
        "KB_HOST_RCLONE_DIR": str(host),
        "KB_OAUTH_ENV_FILE": str(oauth),
        "KB_OFFSITE_CONF": str(settings),
        "KB_RCLONE_BIN": str(rclone),
    }
    token = {
        "access_token": "access",
        "token_type": "Bearer",
        "refresh_token": "refresh",
        "expiry": "",
    }
    path = web / "drive_token.json"
    for bad in (
        dict(token, extra="bad"),
        dict(token, expiry=3),
        {k: v for k, v in token.items() if k != "refresh_token"},
    ):
        path.write_text(json.dumps(bad))
        result = _run_offsite(["push", str(dump)], env, tmp_path)
        assert result.returncode != 0
        assert not (tmp_path / "stub.log").exists()
    path.unlink()
    (web / "rclone.conf").write_text(
        "[gdrive]\ntype = sftp\nssh = evil\ntoken = "
        + json.dumps(token)
        + "\n[hostile]\nssh = evil\n"
    )
    result = _run_offsite(["push", str(dump)], env, tmp_path)
    assert result.returncode == 0, result.stderr
    rendered = host / "rclone.conf"
    assert rendered.stat().st_mode & 0o777 == 0o600
    text = rendered.read_text()
    assert text.count("[") == 1 and "[gdrive]" in text
    assert "ssh =" not in text and "type = drive" in text
    assert "gdrive:kb-backups" in (tmp_path / "stub.log").read_text()
    assert "ignoring web-written" in result.stderr
    path.write_text(json.dumps(dict(token, refresh_token="new-refresh")))
    (web / "rclone.conf").write_text("invalid legacy")
    result = _run_offsite(["push", str(dump)], env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "new-refresh" in rendered.read_text()
    oauth.write_text("GOOGLE_CLIENT_ID=example.apps.googleusercontent.com\n")
    (tmp_path / "stub.log").unlink()
    result = _run_offsite(["push", str(dump)], env, tmp_path)
    assert result.returncode != 0 and "oauth.env" in result.stderr
    assert not (tmp_path / "stub.log").exists()
