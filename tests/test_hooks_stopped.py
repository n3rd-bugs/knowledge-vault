"""``mv ~/.claude/kb-flush.env ~/.claude/kb-flush.env.off`` stops the hooks, also what runs then.

Every guide has that line and says that from then on nothing goes to the KB and nothing comes from
it (tests/test_tools_setup.py), and rig case 84 follows it on a machine where nothing is running.
Here something is: an update. The test moves the file away in the middle of it, from inside a
script that it runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_hook_update import machine, release, shelf, url  # noqa: F401 — fixtures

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
