"""The proof that the copies on Drive open with the owner's key and become a vault that answers
(scripts/offsite_proof.sh, open_copies.sh, drill_status.py, offsite.sh pull).

The keys are made for the test, and age is the real one; what it and the other programs get as
arguments and variables is written down. Drive is a folder behind a stand-in for rclone. One test
runs the real code against the test database; the others prove the copies on a small tree.
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import termios
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from kbcore.config import settings
from kbcore.ingest import ingest
from kbworker.digest_backup_lines import backup_alert_lines, backup_fact_lines
from tests.test_backup_archive import BACKUP, _rig, _run, _status
from tests.test_box import sealed
from tests.test_offsite_backup import _run_offsite
from tests.trial_rig import REPO, Rig, SocketDatabase, git

AGE, KEYGEN = shutil.which("age"), shutil.which("age-keygen")
needs_age = pytest.mark.skipif(not (AGE and KEYGEN), reason="needs age: sudo apt install age")
pytestmark = needs_age
swap = pytest.mark.skipif(
    len(Path("/proc/swaps").read_text().splitlines()) < 2, reason="this computer has no swap"
)

NIGHT = "2026-12-24"
FILES = [f"kb-{NIGHT}.sql.zst.age", f"kb-raw-{NIGHT}.tar.zst.age", f"kb-secrets-{NIGHT}.tar.age"]

_LOGGED = """#!/usr/bin/env bash
{ printf '%s ' "$0" "$@"; echo; [ ! -e /dev/fd/3 ] || echo "HOLDS THE KEY"; ulimit -c; env
} >> "$STUB_DIR/tools.log"
"""
_RCLONE = """
case "$1" in
  lsf) ls "$REMOTE" ;;
  copy)
    [ -z "${STUB_HANG_COPY-}" ] || { touch "$STUB_DIR/fetches"; sleep 60; }
    cp -p "$REMOTE/${2##*/}" "$3/" && echo "${2##*/}" >> "$STUB_DIR/fetched" ;;
  *) echo "rclone stub: unexpected argv: $*" >&2; exit 9 ;;
esac
"""
# As the real one it takes the place of the caller. The scope says about itself: no swap.
_SYSTEMD_RUN = """
[ "${*:1:6}" == "--user --scope --quiet -p MemorySwapMax=0 --" ] || exit 9
[ -z "${STUB_NO_SCOPE-}" ] || { echo "Failed to connect to bus" >&2; exit 1; }
own="$STUB_DIR/cgroup$(sed -n s/^0:://p /proc/self/cgroup)"
mkdir -p "$own"
echo "${STUB_SWAP_MAX-0}" > "$own/memory.swap.max"
export KB_CGROUP_DIR="$STUB_DIR/cgroup"
exec "${@:7}"
"""
_ANSWERS = (
    "import time\nprint('ok|services answer||3 of 3')\nprint(f'first-answer|{time.time():.0f}||')\n"
)
_SILENT = "print('failed|services answer||0 of 3')\nraise SystemExit(1)\n"


def _new_key() -> tuple[str, str]:
    made = subprocess.run([KEYGEN], capture_output=True, text=True, check=True)
    return made.stdout.splitlines()[-1], made.stderr.split()[-1]


def _tar(files: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, text in files.items():
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(text.encode()), 0o600
            archive.addfile(member, io.BytesIO(text.encode()))
    return out.getvalue()


class Drive(Rig):
    """A server whose last night lies on Drive, and nowhere else."""

    def __init__(self, root: Path) -> None:
        self.key, self.public = _new_key()
        super().__init__(root)
        self.remote, self.state = root / "remote", self.home / "kb" / "state"
        self.remote.mkdir()
        for name, text in (
            ("rclone", _RCLONE),
            ("systemd-run", _SYSTEMD_RUN),
            ("age", f'exec {AGE} "$@"\n'),
            ("age-keygen", f'exec {KEYGEN} "$@"\n'),
        ):
            self.stand_in(name, _LOGGED + text)
        self.env |= {"REMOTE": str(self.remote), "KB_ENV_FILE": str(self.settings / ".env")}
        self.push(NIGHT)
        for path in self.backups.iterdir():
            path.unlink()
        self.proof, self.tree = self.trial / "proof", REPO

    def write_settings(self, *lines: str, models: str = "http://127.0.0.1:2") -> None:
        super().write_settings(
            "KB_RCLONE_REMOTE=acme:copies",
            f"KB_AGE_RECIPIENT={self.public}",
            f"KB_SECRETS_RECIPIENT={self.public}",
            "COMPOSE_PROFILES=ntfy,public",
            f"KB_TOKEN=kbt_{'0' * 32}",
            *lines,
            models=models,
        )

    def push(self, night: str, *, without: str = "") -> None:
        """The three copies of a night. ``without`` leaves one file out of the settings."""
        self.seal(f"kb-{night}.sql.zst", self.write_dump(night).read_bytes())
        self.seal(f"kb-raw-{night}.tar.zst", self.write_originals(night).read_bytes())
        parts = [
            {".env": (self.settings / ".env").read_text(), "hook-release.key": "0" * 32},
            {"user.db": "phones"},
            {"fastmcp/clients.json": "{}"},
        ]
        parts = [
            {name: text for name, text in p.items() if without not in name.split("/")}
            for p in parts
        ]
        self.seal(f"kb-secrets-{night}.tar", b"".join(map(_tar, parts)))

    def seal(self, name: str, data: bytes, public: str = "") -> None:
        with (self.remote / f"{name}.age").open("wb") as out:
            subprocess.run([AGE, "-r", public or self.public], input=data, stdout=out, check=True)

    def small(self, checks: str = _ANSWERS) -> None:
        """From now on the proof belongs to a small tree, where a trial takes a second."""
        self.tree = Path(self.small_tree())
        shutil.copytree(REPO / "scripts", self.tree / "scripts")
        (self.tree / "scripts" / "trial_checks.py").write_text(checks)
        (self.tree / ".venv").symlink_to(Path(sys.prefix))
        (self.tree / ".gitignore").write_text(".venv\n__pycache__\n")
        git(self.tree, "add", "-A")
        git(self.tree, "commit", "-q", "-m", "scripts")

    def proof_command(self, *args: str) -> list[str]:
        return ["bash", str(self.tree / "scripts" / "offsite_proof.sh"), *args]

    def prove(self, *args: str, key: str | None = None, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.proof_command(*args),
            env=self.env | env,
            input=self.key + "\n" if key is None else key,
            capture_output=True,
            text=True,
            timeout=300,
        )

    def written_down(self) -> dict | None:
        path = self.state / "restore-drill.json"
        return json.loads(path.read_text()) if path.exists() else None

    def fetched(self) -> list[str]:
        path = self.stub / "fetched"
        return path.read_text().split() if path.exists() else []

    def nothing_open(self) -> bool:
        return self.nothing_left() and not (self.proof / "drive").exists()

    def files_with(self, text: str) -> list[Path]:
        paths = [path for path in self.root.rglob("*") if path.is_file()]
        return [path for path in paths if text.encode() in path.read_bytes()]


@pytest.fixture
def drive(tmp_path: Path) -> Drive:
    return Drive(tmp_path)


@pytest.fixture
def small(drive: Drive) -> Drive:
    drive.small()
    return drive


# --- the proof ------------------------------------------------------------------------------------
@sealed
def test_the_copies_on_drive_become_a_vault_that_answers(kb, drive):
    """The real code, and the key as a PC sends the file: with comments and the ends of Windows."""
    for n in range(4):
        ingest("acme", "decision", f"The gearbox of model {n} is oiled", f"Take oil {n} for it.")
    server = SocketDatabase(drive.stub / "pg.sock")
    sent = f"# created: 2026-08-03\r\n# public key: {drive.public}\r\n{drive.key}\r\n"
    try:
        done = drive.prove(key=sent)
    finally:
        server.close()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "proof: PROVEN — the copies of 2026-12-24" in done.stdout
    record = drive.written_down()
    assert record.pop("time") > "2026-12"
    assert record == {
        "mode": "offsite", "identity": "present", "result": "pass", "dump": f"kb-{NIGHT}.sql.zst",
        "settings_shape": "ok", "settings_members": "ok",
    }  # fmt: skip
    assert " source=drive/kb-2026-12-24 " in drive.log()[0]
    assert drive.log()[0].endswith(" verdict=ok")

    assert drive.fetched() == FILES and drive.nothing_open() and not drive.proof.exists()
    assert sorted(path.name for path in drive.remote.iterdir()) == FILES, "Drive is only read"
    told = (drive.stub / "tools.log").read_text()  # all arguments and variables
    assert "age -d -i - " in told and "age-keygen -y" in told
    assert drive.key not in done.stdout + done.stderr + told
    assert "HOLDS THE KEY" not in told, "not even the way to it is passed on"
    assert drive.files_with(drive.key) == []
    assert "kbt_" not in done.stdout + done.stderr


@sealed
def test_another_key_writes_nothing_down_and_the_copies_wait(small):
    assert small.prove().returncode == 0
    before = small.written_down()
    small.stub.joinpath("fetched").unlink()
    done = small.prove(key=_new_key()[0])
    assert done.returncode == 3 and "NOT THE KEY" in done.stderr
    assert f"made for {small.public[:10]}...{small.public[-6:]}" in done.stderr
    assert small.written_down() == before and small.nothing_open() and len(small.log()) == 1
    for nothing in ("", "a wrong file\n", small.key[:-1] + "\n"):
        assert small.prove(key=nothing).returncode == 3
    assert small.fetched() == FILES, "once is enough for all of them"
    assert small.prove().returncode == 0
    assert small.fetched() == FILES and not small.proof.exists()
    assert small.written_down()["time"] > before["time"]


@sealed
@pytest.mark.parametrize("name", FILES)
def test_a_copy_that_is_cut_is_written_down_as_a_failure(small, name):
    assert small.prove().returncode == 0
    proven = small.written_down()["time"]
    copy = small.remote / name
    copy.write_bytes(copy.read_bytes()[:-20])
    done = small.prove()
    assert done.returncode == 1 and f"DAMAGED — {name} does not open" in done.stderr
    record = small.written_down()
    assert (record["mode"], record["result"]) == ("offsite", "failed")
    assert record["offsite_proven_at"] == proven, "the last good date stays"
    assert "ALERT: restore drill failed" in backup_alert_lines({"restore_drill": record})
    assert len(small.log()) == 1, "no trial of half a copy"
    assert small.nothing_open() and not small.proof.exists()


def test_a_copy_for_a_key_that_nobody_has_is_a_failure(small):
    """The settings name the owner's key, but the file on Drive was made for another one."""
    small.seal(FILES[0][: -len(".age")], b"dump", _new_key()[1])
    done = small.prove()
    assert done.returncode == 1 and "DAMAGED — kb-2026-12-24.sql.zst.age" in done.stderr
    assert "no identity matched" in done.stderr and small.written_down()["result"] == "failed"


@pytest.mark.parametrize("name", [".env", "hook-release.key", "user.db", "fastmcp"])
def test_settings_that_lack_a_file_are_a_failure(small, name):
    signs = small.settings / "hook-release.key"
    signs.write_text("0" * 32)
    os.utime(signs, (1, 1))
    small.push(NIGHT, without=name)
    done = small.prove()
    assert done.returncode == 1 and f"the settings copy lacks {name}\n" in done.stderr
    record = small.written_down()
    assert (record["result"], record["settings_members"]) == ("failed", "failed")
    assert small.log() == [] and small.nothing_open()


@sealed
def test_a_file_that_is_younger_than_the_copy_need_not_be_in_it(small):
    (small.settings / "oauth.env").write_text("KB_X=1\n")
    assert small.prove().returncode == 0
    os.utime(small.settings / "oauth.env", (1, 1))
    assert "the settings copy lacks oauth.env" in small.prove().stderr


class _Asked(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.asked.append(self.path)
        self.send_response(200)
        self.end_headers()


class _ModelServer(ThreadingHTTPServer):
    """It writes down what it is asked."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Asked)
        self.url, self.asked = f"http://127.0.0.1:{self.server_port}", []
        Thread(target=self.serve_forever, daemon=True).start()


_ASKS = """
import pathlib, socket
way = socket.socket(socket.AF_UNIX)
way.connect("/run/kb/tcp-11434")
way.sendall(b"GET /a-private-question HTTP/1.0\\r\\n\\r\\n")
assert b" 200 " in way.recv(99)
print("ok|ways out||", *sorted(path.name for path in pathlib.Path("/run/kb").glob("tcp-*")))
"""


@sealed
def test_forged_settings_lead_no_question_to_another_server(drive):
    """Anybody can encrypt for a public key, so a copy that opens can be a forged one."""
    drive.small(_ASKS + _ANSWERS)
    foreign, own = _ModelServer(), _ModelServer()
    drive.write_settings(f"KB_RERANK_URL={foreign.url}", models=foreign.url)
    drive.push(NIGHT)
    drive.write_settings(models=own.url)
    done = drive.prove()
    assert done.returncode == 0, done.stdout + done.stderr
    assert re.search(r"^  ways out +tcp-11434 +ok$", done.stdout, re.M), done.stdout
    assert (foreign.asked, own.asked) == ([], ["/a-private-question"])


@sealed
def test_a_dump_without_a_vault_in_it_is_a_failure(small):
    """It opens and it loads, but it is the dump of another database."""
    (small.stub / "counts").unlink()
    done = small.prove()
    assert done.returncode == 1 and "does not hold the tables of a vault" in done.stderr
    assert small.written_down()["result"] == "failed" and small.nothing_open()


@sealed
def test_a_vault_that_does_not_answer_is_a_failure(drive):
    drive.small(_SILENT)
    done = drive.prove()
    assert done.returncode == 1 and "NOT PROVEN" in done.stdout
    assert drive.written_down()["result"] == "failed" and drive.nothing_open()
    assert drive.log()[0].endswith(" verdict=failed: services answer")


def test_the_copies_are_fetched_without_a_key(small):
    done = subprocess.run(
        small.proof_command("--fetch"), env=small.env, stdin=subprocess.DEVNULL, capture_output=True
    )
    assert done.returncode == 0, done.stderr
    sealed_files = small.proof / "sealed"
    assert sorted(path.name for path in sealed_files.glob("*.age")) == FILES
    assert all(path.read_bytes().startswith(b"age-encry") for path in sealed_files.glob("*.age"))
    assert small.nothing_open() and small.written_down() is None and small.log() == []
    assert "/age" not in (small.stub / "tools.log").read_text()
    assert oct(small.proof.stat().st_mode)[-3:] == "700"
    small.prove("--fetch")
    assert small.fetched() == FILES, "they are there already"
    yesterday = time.time() - 90000
    os.utime(sealed_files / "fetched", (yesterday, yesterday))
    small.prove("--fetch")
    assert small.fetched() == FILES * 2


# --- cut off, and refused -------------------------------------------------------------------------
def _heed_signals() -> None:
    """A test run in the background ignores SIGINT, one under nohup SIGHUP, and so would everything
    it starts."""
    for name in (signal.SIGINT, signal.SIGHUP):
        signal.signal(name, signal.SIG_DFL)


def _until(path: Path, proc: subprocess.Popen) -> None:
    for _ in range(600):
        if path.exists():
            return
        assert proc.poll() is None, proc.stderr.read()
        time.sleep(0.1)
    proc.kill()
    raise AssertionError(f"{path.name} never came")


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("when", ["it fetches", "it waits for the key", "the vault is made"])
def test_a_proof_that_is_cut_off_leaves_nothing_open(small, when, name):
    hang, seen = {
        "it fetches": ({"STUB_HANG_COPY": "1"}, small.stub / "fetches"),
        "it waits for the key": ({}, small.proof / "drive"),
        "the vault is made": ({"STUB_HANG": "1"}, small.stub / "hangs"),
    }[when]
    proc = subprocess.Popen(
        small.proof_command(),
        env=small.env | hang,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        preexec_fn=_heed_signals,
    )
    if when == "the vault is made":
        proc.stdin.write(small.key.encode())
        proc.stdin.close()
    _until(seen, proc)
    proc.send_signal(getattr(signal, name))
    assert proc.wait(timeout=60) == 128 + getattr(signal, name), proc.stderr.read()
    assert small.nothing_open() and small.written_down() is None
    assert small.files_with(small.key) == []
    whole = (small.proof / "sealed" / "fetched").exists()
    assert whole == (when != "it fetches"), "only whole copies are used again"


def test_what_a_power_cut_left_open_goes_with_one_command(small):
    proc = subprocess.Popen(
        small.proof_command(), env=small.env | {"STUB_HANG": "1"}, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
    )  # fmt: skip
    proc.stdin.write(small.key.encode())
    proc.stdin.close()
    _until(small.stub / "hangs", proc)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    assert (small.proof / "drive" / "settings" / ".env").exists(), "nobody was there to clean up"
    done = small.prove("--clean", key="")
    assert (done.returncode, done.stderr) == (0, "") and small.nothing_open()
    assert not small.proof.exists() and small.written_down() is None
    assert small.fetched() == FILES, "nothing is fetched for it"


@sealed
def test_a_trial_that_does_not_begin_proves_nothing(small):
    """The last line of the log is then the "ok" of an earlier one."""
    assert small.prove().returncode == 0
    before = small.written_down()
    taken = 'echo /home/other/kb/trial > "$STUB_DIR/container"\n'  # while the copies are fetched
    small.stand_in("rclone", _LOGGED + _RCLONE + taken)
    done = small.prove()
    assert done.returncode == 2 and "the trial did not begin" in done.stderr, done.stderr
    assert small.written_down() == before and "PROVEN" not in done.stdout
    assert not (small.proof / "drive").exists() and len(small.log()) == 1


@sealed
def test_a_connection_that_breaks_is_no_failed_proof(small):
    proc = subprocess.Popen(
        small.proof_command(),
        env=small.env | {"STUB_HANG": "1"},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    proc.stdin.write(small.key.encode())
    proc.stdin.close()
    _until(small.stub / "hangs", proc)
    proc.stdout.close()
    proc.stderr.close()
    (small.stub / "hangs").unlink()
    assert proc.wait(timeout=60) != 0
    assert small.log()[0].endswith(" verdict=cut off")
    assert small.nothing_open() and small.written_down() is None


def test_what_it_refuses(small, tmp_path):
    def refused(said: str, *args: str, **env: str) -> None:
        done = small.prove(*args, **env)
        assert done.returncode == 2 and said in done.stderr, done.stderr
        assert small.written_down() is None and small.nothing_open() and small.log() == []

    refused("unknown argument '--live'", "--live")
    refused("there is no /nonexistent", KB_ENV_FILE="/nonexistent")
    refused("docker does not answer", STUB_DOCKER_RC="1")
    precious = small.proof / "precious"
    precious.parent.mkdir(parents=True)
    precious.write_text("not ours")
    refused("no proof has made it")
    assert precious.read_text() == "not ours"
    shutil.rmtree(small.proof)
    for lock, said in ((".proof-lock", "another proof is running"), (".lock", "another trial")):
        with (small.trial / lock).open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            refused(said)
    (small.remote / FILES[2]).rename(tmp_path / "away")
    refused("no night has its dump, originals and settings on acme:copies")
    refused("the copies did not come", "--fetch")
    (tmp_path / "away").rename(small.remote / FILES[2])
    small.stand_in("df", "#!/bin/sh\necho Avail; echo 1000\n")
    refused("a proof needs 1 GB free")


@swap
@pytest.mark.parametrize(
    "env, said",
    [
        ({"STUB_NO_SCOPE": "1"}, "systemd gives no scope without swap"),
        ({"STUB_SWAP_MAX": "max"}, "the scope may still use the swap"),
    ],
)
def test_without_a_scope_that_keeps_off_the_swap_the_key_is_not_read(small, env, said):
    here, there = os.pipe()
    os.write(there, small.key.encode())
    done = subprocess.run(
        small.proof_command(), env=small.env | env, stdin=here, capture_output=True, text=True
    )
    assert done.returncode == 2 and said in done.stderr
    assert os.read(here, 4096).decode() == small.key, "nobody has touched it"
    os.close(here)
    os.close(there)


def test_no_core_file_or_child_environment_can_hold_the_key(small, tmp_path):
    """Although the caller's shell allows them."""
    (tmp_path / "into").mkdir()
    opened = f"bash {REPO}/scripts/open_copies.sh {tmp_path}/into {small.remote}/{FILES[2]}"
    command = ["bash", "-c", f'ulimit -Sc "$(ulimit -Hc)" && {opened}']
    small.env.update(KEY="", line="")
    subprocess.run(command, env=small.env, input=small.key, text=True, check=True)
    told = (small.stub / "tools.log").read_text()
    assert "age -d -i - " in told and set(re.findall(r"^(\d+|unlimited)$", told, re.M)) == {"0"}
    assert small.key not in told


# --- the key in a terminal ------------------------------------------------------------------------
def _in_terminal(small: Drive, *typed: bytes) -> tuple[str, int, bool]:
    """What the terminal showed, the exit code, and whether it shows again what is typed."""
    outer, inner = pty.openpty()

    def own_terminal() -> None:
        _heed_signals()
        os.setsid()
        fcntl.ioctl(inner, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(
        small.proof_command(), env=small.env, stdin=inner, stdout=inner, stderr=inner,
        preexec_fn=own_terminal,
    )  # fmt: skip
    shown = b""
    deadline = time.monotonic() + 60
    left = list(typed)
    while proc.poll() is None or select.select([outer], [], [], 0)[0]:
        assert time.monotonic() < deadline, shown
        if select.select([outer], [], [], 0.1)[0]:
            shown += os.read(outer, 4096)
        if left and b"Nothing is shown: " in shown:
            os.write(outer, left.pop(0))
    echoes = bool(termios.tcgetattr(inner)[3] & termios.ECHO)
    os.close(inner)
    os.close(outer)
    return shown.decode(), proc.returncode, echoes


@sealed
def test_in_a_terminal_it_asks_and_shows_nothing(small):
    pasted = f"# public key: {small.public}\n{small.key}\necho a line behind the key\n"
    shown, code, echoes = _in_terminal(small, pasted.encode())
    assert code == 0 and "PROVEN" in shown, shown
    assert small.key not in shown and "a line behind the key" not in shown
    assert echoes and small.files_with(small.key) == []


def test_ctrl_c_at_the_question_gives_the_terminal_back(small):
    shown, code, echoes = _in_terminal(small, b"\x03")
    assert code == 130 and echoes, shown
    assert small.nothing_open() and small.written_down() is None


# --- the copies and their two keys ----------------------------------------------------------------
def test_the_settings_can_have_a_key_of_their_own(small, tmp_path):
    """Then both keys come one after the other, and one alone says which is missing."""
    other, public = _new_key()
    small.write_settings(f"KB_SECRETS_RECIPIENT={public}")
    small.seal(f"kb-secrets-{NIGHT}.tar", _tar({".env": "KB_X=1\n"}), public)
    done = small.prove()
    assert done.returncode == 3 and f"made for {public[:10]}...{public[-6:]}" in done.stderr
    into = tmp_path / "into"
    into.mkdir()
    command = ["bash", str(REPO / "scripts" / "open_copies.sh")]
    copies = [str(small.remote / name) for name in FILES]

    def opened(keys: str, *made_for: str) -> subprocess.CompletedProcess:
        said = [word for one in made_for for word in ("--made-for", one)]
        return subprocess.run(
            [*command, *said, str(into), *copies], env=small.env, input=keys, capture_output=True,
            text=True,
        )  # fmt: skip

    both = f"{small.key}\n{other}\n"
    assert opened(both, small.public, public).returncode == 0
    assert sorted(path.name for path in into.iterdir()) == [
        f"kb-{NIGHT}.sql.zst", f"kb-raw-{NIGHT}.tar.zst", "settings",
    ]  # fmt: skip
    assert (into / "settings" / ".env").read_text() == "KB_X=1\n"
    assert oct((into / "settings").stat().st_mode)[-3:] == "700"
    # Without settings that name a public key, as on a new machine, age itself knows.
    done = opened(small.key + "\n")
    assert done.returncode == 3 and f"{FILES[2]} is made for another one" in done.stderr


def test_a_key_that_the_web_page_has_written_counts_for_the_dump(small):
    conf = small.home / "kb" / "webconf" / "offsite.env"
    conf.parent.mkdir()
    conf.write_text(f"KB_AGE_RECIPIENT={_new_key()[1]}\n")
    assert small.prove().returncode == 3
    conf.write_text("KB_AGE_RECIPIENT=age1$(touch /tmp/x)\n")
    small.write_settings("KB_AGE_RECIPIENT=")
    assert "NOT THE KEY" not in small.prove().stderr


def test_pull_takes_the_newest_night_that_has_all_three(small, tmp_path):
    before = [name.replace("12-24", "12-23") for name in FILES]
    tomorrow = [name.replace("12-24", "12-25") for name in FILES[:2]]
    for name in (*before, *tomorrow, "photo.age", "kb-secrets-2026-12-25.members"):
        (small.remote / name).write_text("old")
    env = small.env | {"KB_RCLONE_REMOTE": "acme:copies"}
    for n, wanted in enumerate((FILES, before)):  # the second time one of the 24th is missing
        into = tmp_path / f"into{n}"
        into.mkdir()
        done = _run_offsite(["pull", str(into)], env | {"KB_ENV_FILE": "/dev/null"}, tmp_path)
        assert done.returncode == 0, done.stderr
        assert done.stdout.splitlines() == [str(into / name) for name in wanted]
        assert sorted(path.name for path in into.iterdir()) == wanted
        (small.remote / FILES[1]).unlink(missing_ok=True)
    assert _run_offsite(["pull"], env, tmp_path).returncode == 1
    assert _run_offsite(["pull", str(tmp_path / "away")], env, tmp_path).returncode == 1


# --- the date of the last proof -------------------------------------------------------------------
def _drill(state: Path, mode: str, result: str) -> dict:
    subprocess.run(
        [sys.executable, REPO / "scripts" / "drill_status.py", state, mode, "present", result,
         "kb-2026-12-24.sql.zst", "ok", "ok"], check=True,
    )  # fmt: skip
    return json.loads((state / "restore-drill.json").read_text())


def test_the_date_outlives_the_drills_that_follow(tmp_path):
    rig = _rig(tmp_path)
    state = tmp_path / "home" / "kb" / "state"
    state.mkdir(parents=True, exist_ok=True)
    proven, failed = _drill(state, "offsite", "pass")["time"], None
    for mode, result in (
        ("local", "pass"), ("offsite", "failed"), ("local", "pass"), ("local", "failed"),
    ):  # fmt: skip
        record = _drill(state, mode, result)
        assert record["offsite_proven_at"] == proven and record["time"] > proven
        assert record.get("offsite_failed_at") == failed
        failed = record["time"] if mode == "offsite" else failed
    _run(BACKUP, rig["env"])
    assert _status(rig)[1]["offsite_proven_at"] == proven
    again = _drill(state, "offsite", "pass")
    assert not {"offsite_proven_at", "offsite_failed_at"} & set(again) and again["time"] > proven
    _run(BACKUP, rig["env"])
    assert _status(rig)[1]["offsite_proven_at"] == again["time"]


def test_without_a_proof_the_record_of_a_drill_is_as_it_was(tmp_path):
    for before in (None, "no json", "[]", '{"mode": "local", "result": "pass", "time": "x"}'):
        if before:
            (tmp_path / "restore-drill.json").write_text(before)
        record = _drill(tmp_path, "local", "pass")
        assert list(record) == [
            "time", "mode", "identity", "result", "dump", "settings_shape", "settings_members",
        ]  # fmt: skip
        assert [path.name for path in tmp_path.iterdir()] == ["restore-drill.json"]


# --- the reminder ---------------------------------------------------------------------------------
SUNDAY = datetime(2026, 12, 27, 6, 0, tzinfo=UTC)


def _counts(**backup: object) -> dict:
    return {
        "backup": {"ended_at": SUNDAY.isoformat(), "offsite_enabled": True, **backup},
        "restore_drill": {"time": SUNDAY.isoformat(), "mode": "local", "result": "pass"},
    }


def _ago(days: int) -> str:
    return (SUNDAY - timedelta(days=days)).isoformat()


def test_a_local_drill_does_not_silence_a_proof_that_failed(monkeypatch):
    """The one runs by itself every month, the other needs the owner."""
    monkeypatch.setattr(settings, "kb_weekly_day", "sun")
    counts = _counts()
    counts["restore_drill"]["offsite_failed_at"] = "2026-12-24T12:00:00+00:00"
    line = ["ALERT: the last proof of the offsite copy failed on 2026-12-24"]
    for unpaged in (False, True):  # no failed unit has sent a page for it
        assert backup_alert_lines(counts, SUNDAY, unpaged=unpaged) == line
    assert backup_alert_lines(counts, SUNDAY + timedelta(days=1)) == [], "once a week"
    off = counts | {"backup": _counts(offsite_enabled=False)["backup"]}
    assert backup_alert_lines(off, SUNDAY) == []
    counts["restore_drill"] |= {"mode": "offsite", "result": "failed"}
    assert backup_alert_lines(counts, SUNDAY) == ["ALERT: restore drill failed"], "not twice"


def test_once_a_week_the_morning_message_asks_for_the_key(monkeypatch):
    monkeypatch.setattr(settings, "kb_weekly_day", "sun")

    def asks(counts: dict, now: datetime = SUNDAY) -> list[str]:
        monkeypatch.setattr(settings, "kb_offsite_proof_days", 0)
        off = backup_fact_lines(counts, now, UTC)
        monkeypatch.setattr(settings, "kb_offsite_proof_days", 100)
        on = backup_fact_lines(counts, now, UTC)
        assert on[: len(off)] == off and len(off) <= 1, "with 0 nothing is new"
        assert all(line.isascii() for line in on)
        return on[len(off) :]

    where = "bring the key: scripts/offsite_proof.sh"
    old, never = _counts(offsite_proven_at=_ago(101)), _counts()
    assert asks(old) == [f"offsite copy: not opened since 2026-09-17, {where}"]
    assert asks(never) == [f"offsite copy: never opened, {where}"]
    assert asks(old, SUNDAY + timedelta(days=1)) == [], "on the day of the weekly report only"
    assert asks(_counts(offsite_proven_at=_ago(99))) == []
    assert asks(_counts(offsite_enabled=False)) == []
    for proof in (
        {"mode": "offsite", "result": "pass", "time": _ago(3)},
        {"mode": "local", "result": "pass", "time": _ago(1), "offsite_proven_at": _ago(3)},
    ):
        assert asks(old | {"restore_drill": proof}) == [], "the backup has not seen it yet"
    failed = {"mode": "offsite", "result": "failed", "time": _ago(3)}
    assert len(asks(old | {"restore_drill": failed})) == 1
    for broken in ({}, {"backup": None}, {"backup": {"missing": True}, "restore_drill": "much"}):
        assert asks(broken) == []
