"""scripts/box.sh: what runs inside cannot see or reach the live system. With the real bwrap:
the walls are the kernel's, so a stand-in would prove nothing."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BOX = REPO / "scripts" / "box.sh"


def _bwrap_works() -> bool:
    if shutil.which("bwrap") is None:
        return False
    trial = ["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"]
    return subprocess.run(trial, capture_output=True).returncode == 0


sealed = pytest.mark.skipif(
    not _bwrap_works(), reason="needs bwrap and unprivileged user namespaces"
)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """The caller's own home folder, with a file in it that nobody inside may see."""
    path = tmp_path / "owner"
    (path / "kb").mkdir(parents=True)
    (path / "kb" / "planted").write_text("live data")
    return path


# Every folder there is, the system's apart.
_SYSTEM = " -o ".join(f"-path {d} -prune" for d in ("/usr", "/etc", "/proc", "/dev"))
FOLDERS = f"find / {_SYSTEM} -o -type d -print"


def _box(home: Path, *args: str, env: dict[str, str] | None = None, **kw):
    base = {"PATH": os.environ["PATH"], "HOME": str(home)} | (env or {})
    return subprocess.run(
        ["bash", str(BOX), *args], env=base, capture_output=True, text=True, timeout=60, **kw
    )


@sealed
def test_the_caller_s_folders_and_variables_are_not_there(home):
    live = {"KB_TOKEN": "kbt_" + "0" * 32, "DOCKER_HOST": "unix:///run/docker.sock"}
    seen = _box(home, "--", "bash", "-c", f"env; {FOLDERS}", env=live)
    assert seen.returncode == 0, seen.stderr
    lines = seen.stdout.splitlines()
    names = {line.split("=")[0] for line in lines if not line.startswith("/")}
    assert names == {"HOME", "PATH", "LANG", "TERM", "PWD", "SHLVL", "_"}
    # An empty home folder at its usual path, and nothing else.
    folders = {line for line in lines if line.startswith("/")}
    assert folders == {"/", "/run", "/tmp", str(home), *map(str, home.parents)}


@sealed
def test_the_home_folder_given_is_the_only_place_that_keeps_what_was_written(home, tmp_path):
    given = tmp_path / "given"
    given.mkdir()
    done = _box(
        home,
        "--home",
        str(given),
        "--",
        "bash",
        "-c",
        "echo kept > ~/note; echo gone > /tmp/note; "
        "for d in /usr /etc /; do touch $d/written 2>/dev/null && echo written in $d; done; "
        "ls ~/kb; true",
    )
    assert done.returncode == 0, done.stderr
    assert (given / "note").read_text() == "kept\n"
    # The root folder itself is in memory, so a file there is gone with the box.
    assert done.stdout.split("\n")[0] in ("written in /", "")
    assert "written in /usr" not in done.stdout and "written in /etc" not in done.stdout
    assert not Path("/written").exists() and not (home / "note").exists()
    assert "planted" not in done.stdout


def _tcp(port: int) -> str:
    return f"exec 3<>/dev/tcp/127.0.0.1/{port}"


@sealed
def test_a_port_of_this_computer_does_not_answer_inside(home):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            pass  # it does answer out here
        inside = _box(home, "--", "bash", "-c", _tcp(port))
    assert inside.returncode != 0 and "Connection refused" in inside.stderr


@sealed
def test_there_is_no_way_to_another_computer(home):
    inside = _box(home, "--", "bash", "-c", "cat /proc/net/route; exec 3<>/dev/tcp/192.0.2.1/443")
    assert inside.returncode != 0 and "unreachable" in inside.stderr
    assert len(inside.stdout.splitlines()) == 1, "the head line only: there is no route"


@sealed
def test_a_port_opened_inside_is_not_there_outside(home):
    code = (
        "import socket, sys\n"
        "s = socket.create_server(('127.0.0.1', 0))\n"
        "print(s.getsockname()[1], flush=True)\n"
        "socket.create_connection(s.getsockname(), timeout=5)\n"
        "print('answers inside', flush=True)\n"
        "sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        ["bash", str(BOX), "--", "/usr/bin/python3", "-c", code],
        env={"PATH": os.environ["PATH"], "HOME": str(home)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        port = int(proc.stdout.readline())
        assert proc.stdout.readline() == "answers inside\n"
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2)
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)


@sealed
def test_a_socket_in_the_given_folder_is_the_only_way_out(home, tmp_path):
    folder = tmp_path / "sock"
    folder.mkdir()
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(folder / "db"))
        server.listen()

        def answer() -> None:
            peer, _ = server.accept()
            with peer:
                peer.sendall(b"the database\n")

        threading.Thread(target=answer, daemon=True).start()
        code = (
            "import socket; s = socket.socket(socket.AF_UNIX); s.connect('/run/kb/db');"
            "print(s.recv(99).decode(), end='')"
        )
        got = _box(home, "--sock", str(folder), "--", "/usr/bin/python3", "-c", code)
    assert (got.returncode, got.stdout) == (0, "the database\n"), got.stderr
    put = _box(home, "--sock", str(folder), "--", "touch", "/run/kb/new")
    assert put.returncode != 0 and not (folder / "new").exists()


@sealed
def test_a_folder_that_the_caller_holds_open_does_not_come_along(home):
    held = os.open(home / "kb", os.O_RDONLY)
    try:
        seen = _box(home, "--", "bash", "-c", f"cat /proc/self/fd/{held}/planted", pass_fds=(held,))
    finally:
        os.close(held)
    assert seen.returncode != 0 and "live data" not in seen.stdout


@sealed
def test_the_python_environment_runs_inside_and_cannot_be_changed(home):
    venv = Path(sys.prefix)
    code = "import psycopg, sys; print(sys.prefix); open(sys.prefix + '/written', 'w')"
    try:
        seen = _box(home, "--python", str(venv), "--", "python", "-c", code)
        assert not (venv / "written").exists()
    finally:  # or one fault would fail every later run in this environment
        (venv / "written").unlink(missing_ok=True)
    assert seen.stdout == f"{venv.resolve()}\n", seen.stderr
    assert "Read-only file system" in seen.stderr


@sealed
@pytest.mark.parametrize("where", ["/bin", "~/bin"])
def test_what_lies_around_the_interpreter_does_not_come_along(home, tmp_path, where):
    """An environment made with the Python in /bin or ~/bin names that folder, and the one around
    it is then the whole computer or the home folder itself."""
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    folders = {"/run", "/tmp", *map(str, [home, *home.parents, venv, venv / "bin"])}
    program = Path(where.replace("~", str(home))) / "python3"
    if where == "~/bin":
        program.parent.mkdir()
        shutil.copy("/usr/bin/true", program)
        folders.add(str(program.parent))
    (venv / "bin" / "python").symlink_to(program)
    (venv / "pyvenv.cfg").write_text(f"home = {program.parent}\n")
    seen = _box(home, "--python", str(venv), "--", "bash", "-c", f"python -c '' && {FOLDERS}")
    assert seen.returncode == 0, seen.stderr
    assert set(seen.stdout.splitlines()) == folders


@sealed
def test_the_command_s_own_exit_code_comes_back(home):
    assert _box(home, "--", "bash", "-c", "exit 7").returncode == 7


@sealed
def test_nothing_goes_on_inside_after_the_caller_was_killed(home):
    marker = "271828"
    caller = subprocess.Popen(
        ["bash", "-c", f'bash "{BOX}" -- sleep {marker} & wait'],
        env={"PATH": os.environ["PATH"], "HOME": str(home)},
    )

    def running() -> bool:
        found = subprocess.run(["pgrep", "-fx", f"sleep {marker}"], capture_output=True)
        return found.returncode == 0

    def reaches(state: bool) -> bool:
        for _ in range(100):
            if running() is state:
                return True
            time.sleep(0.1)
        return False

    assert reaches(True), "the command never started"
    caller.kill()
    caller.wait()
    assert reaches(False), "the command outlived its caller"


def test_it_refuses_before_it_runs_anything(home, tmp_path):
    ran = tmp_path / "ran"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("bash", "readlink", "sed", "dirname"):
        (bindir / tool).symlink_to(shutil.which(tool))
    without = _box(home, "--", "touch", str(ran), env={"PATH": str(bindir)})
    assert without.returncode == 2 and "bwrap is missing" in without.stderr
    (bindir / "bwrap").write_text(f"#!/bin/bash\n> {ran}\n")
    (bindir / "bwrap").chmod(0o755)
    env = {"PATH": str(bindir)}
    for args, said in (
        ((), "no command"),
        (("--",), "no command"),
        (("ls",), "unknown argument 'ls'"),
        (("--home", str(tmp_path / "absent"), "--", "ls"), "--home needs a folder"),
        (("--home", str(home), "--", "ls"), "your own home folder"),
        (("--home", str(home.parent), "--", "ls"), "your own home folder"),
        (("--home", "/", "--", "ls"), "your own home folder"),
        (("--sock", "/", "--", "ls"), "your own home folder"),
        (("--python", str(home), "--", "ls"), "your own home folder"),
        (("--python", str(bindir), "--", "ls"), "not a Python environment"),
    ):
        refused = _box(home, *args, env=env)
        assert refused.returncode == 2 and said in refused.stderr, (args, refused.stderr)
    assert not ran.exists()
