"""``mv ~/.claude/kb-flush.env ~/.claude/kb-flush.env.off`` stops the hooks, also what runs then.

Every guide has that line and says what it does (tests/test_tools_setup.py), and rig case 84
follows it on a machine where nothing is running. Here something is: an update, a session that waits
for mail, a long transfer. Each test moves the file away in the middle of it, from inside a program
that the script calls.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import pytest

from tests.test_capture_funnel import FAKE_PROJECT_TOKEN, _hook_home, _Recorder, requires_curl
from tests.test_hook_flush_sending import _fire, _grow, _log, _offset
from tests.test_hook_install import FAKE_TOKEN, KB, _enrol, _reply
from tests.test_hook_update import machine, release, shelf, url  # noqa: F401 — fixtures
from tests.test_session_mail_client import NO_MAIL, _ok, app, pc, server, srv  # noqa: F401

STOP = 'mv "$HOME/.claude/kb-flush.env" "$HOME/.claude/kb-flush.env.off"'


def _start_again(home: Path) -> None:
    settings = home / ".claude" / "kb-flush.env"
    assert not settings.exists(), "the machine is stopped until its owner puts the file back"
    settings.with_name("kb-flush.env.off").rename(settings)


@pytest.mark.parametrize("script", ["kb-selftest.sh", "install.sh"])
def test_an_update_does_not_start_them_again(machine, shelf, monkeypatch, script):  # noqa: F811
    """An update starts with a session, and the first words in it may be "stop the hooks". The
    installer then found no settings, took the machine for a new one and wrote some."""
    first, rest = (shelf / script).read_text().split("\n", 1)
    assert first.startswith("#!")
    in_the_middle = f'case "$HOME" in *"a machine") {STOP} ;; esac'
    (shelf / script).write_text(f"{first}\n{in_the_middle}\n{rest}")
    made = release(shelf, 8, monkeypatch)
    kept = (machine.home / ".claude" / "kb-flush.env").read_bytes()
    # The sweep is switched off in the settings, which the installer cannot read now.
    assert b"KB_SWEEP_INTERVAL=0" in kept
    timer = machine.home / "timer"
    timer.touch()
    machine.program("systemctl", '#!/bin/sh\necho "$*" >>"$HOME/timer"\necho running\n')

    assert machine.auto()["result"] == "ok" and machine.stamp() == made.version
    log = (machine.setup / "update.log").read_text()
    assert "the hooks are stopped" in log and timer.read_text() == "", log
    _start_again(machine.home)
    assert (machine.home / ".claude" / "kb-flush.env").read_bytes() == kept


def test_a_one_time_code_does(tmp_path):
    """Somebody asked the KB for that. The block of kb_setup can have no list of files here too."""
    home = _hook_home(tmp_path)
    done = _enrol(tmp_path, home, "jq", _reply(), KB_SETUP_MANIFEST_FILE="/dev/null")
    assert done.returncode == 0, done.stderr
    written = (home / ".claude" / "kb-flush.env").read_text().splitlines()
    assert f"KB_REST_URL={KB}" in written and "stopped" not in done.stdout
    assert FAKE_TOKEN in (home / ".claude" / "kb-tokens.env").read_text() + "\n".join(written)


def test_a_session_does_not_go_on_waiting_for_mail(pc, srv):  # noqa: F811
    """It looked every 20 seconds, for up to 12 hours, and named who had written."""
    pc.stub_curl(
        'echo x >>"$HOME/asked"\n'
        f'[ "$(wc -l <"$HOME/asked")" -ne 3 ] || {STOP}\n'
        f'exec {shutil.which("curl")} "$@"'
    )
    done = pc.run("wait", timeout=20)
    assert done.returncode == NO_MAIL and b"the KB hooks are stopped" in done.stderr
    assert done.stdout == b""
    assert len((pc.home / "asked").read_text().split()) == 3, "it asked the KB once more"
    _start_again(pc.home)
    _ok(srv.run("send", "trader/pc", "Up", "-m", "x"))
    assert "subject=Up" in _ok(pc.run("wait", timeout=20))


def test_a_file_that_is_being_replaced_is_no_stop(pc, srv):  # noqa: F811
    """An editor that saves with a rename leaves a moment without it."""
    pc.stub_curl(
        'echo x >>"$HOME/asked"\n'
        f'[ "$(wc -l <"$HOME/asked")" -ne 3 ] || {STOP}\n'
        f'exec {shutil.which("curl")} "$@"'
    )
    sleep = pc.bin / "sleep"  # the second look, a second later, finds the file again
    sleep.write_text(
        '#!/usr/bin/env bash\n[ "$1" != 1 ] || (cd "$HOME/.claude" && mv kb-flush.env.off '
        f'kb-flush.env)\nexec {shutil.which("sleep")} "$@"\n'
    )
    sleep.chmod(0o755)
    waiting = pc.start("wait")
    try:
        deadline = time.monotonic() + 20
        asked = pc.home / "asked"
        while not asked.exists() or len(asked.read_text().split()) < 5:
            assert waiting.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        _ok(srv.run("send", "trader/pc", "Up", "-m", "x"))
        assert b"subject=Up" in waiting.communicate(timeout=20)[0]
    finally:
        waiting.kill()


def test_a_machine_that_never_had_the_file_waits_for_mail(pc, srv, server):  # noqa: F811
    (pc.home / ".claude" / "kb-flush.env").unlink()
    _ok(srv.run("send", "trader/pc", "Up", "-m", "x"))
    assert "subject=Up" in _ok(pc.run("wait", timeout=20, KB_REST_URL=server))


@requires_curl
@pytest.mark.parametrize("mode", ["rest", "connector"])
def test_a_long_transfer_ends_before_its_next_piece(tmp_path: Path, mode: str):
    """The last text of a session is up to 2 MB in pieces of 24 KB where claude carries them:
    half an hour in which it went on."""
    home = _hook_home(tmp_path)
    work, temp, programs = tmp_path / "work", tmp_path / "temp", home / "bin"
    for folder in (work, temp, programs):
        folder.mkdir()
    name, answer = "claude", "cat >/dev/null; echo 41"
    if mode == "rest":
        name, answer = "curl", f'exec {shutil.which("curl")} "$@"'
    (programs / name).write_text(
        "#!/usr/bin/env bash\n"
        f'case "$*" in *help*) {answer}; exit ;; esac\n'  # what this curl can do, no piece
        'echo x >>"$HOME/pieces"\n'
        f'[ "$(wc -l <"$HOME/pieces")" -ne 2 ] || {STOP}\n'
        f"{answer}\n"
    )
    (programs / name).chmod(0o755)
    transcript = _grow(home, work, records=60)
    pieces = {"KB_FLUSH_CHUNK": "1000", "KB_CONNECTOR_CHUNK": "1000"}
    pieces |= {"PATH": f"{programs}:{os.environ['PATH']}", "TMPDIR": str(temp)}

    def sent() -> int:
        return len((home / "pieces").read_text().split())

    with _Recorder() as rec:
        (home / ".claude" / "kb-flush.env").write_text(
            f"KB_REST_URL={rec.url}\nKB_TOKEN={FAKE_PROJECT_TOKEN}\n"
            if mode == "rest"
            else f"KB_CONNECTOR=1\nCLAUDE_BIN={programs / name}\n"
        )
        _fire(home, transcript, work, ev="SessionEnd", **pieces)
        assert sent() == 2, _log(home)
        assert 0 < int(_offset(home)) < transcript.stat().st_size
        said = _log(home)
        assert "will resume" in said and "FAILED" not in said and "NOT CAPTURED" not in said, said
        assert list(temp.iterdir()) == [], "text of the session is left behind"
        _start_again(home)
        _fire(home, transcript, work, ev="Backfill", **pieces)  # as the sweep does
        assert sent() > 3 and _offset(home) == str(transcript.stat().st_size), _log(home)
