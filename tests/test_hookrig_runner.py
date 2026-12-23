"""tests/hookrig/run.sh answers for the cases it ran: exit 0 green, 1 a case failed, 2 none ran.

The rig itself needs docker. Here the REAL script runs with a PATH that holds a stub docker and an
allowlist of plain tools, so nothing is built or started; HOME and TMPDIR are throwaway too.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parent / "hookrig" / "run.sh"
TOOLS = (
    "bash", "basename", "cat", "cut", "date", "dirname", "find", "flock", "grep", "head", "rm",
    "sed", "seq", "sha256sum", "sleep", "sort", "tail", "tr",
)  # fmt: skip
# `docker run --rm` is a case; everything else (build, network, the stub server) succeeds.
DOCKER = """#!/bin/bash
echo "$*" >> "$STUB_CALLS"
[ "$1 $2" != "run --rm" ] || exit "${STUB_CASE_RC:-0}"
"""


@pytest.fixture()
def rig(tmp_path):
    """``rig(*filters, case_rc=0)`` -> (the finished run, the cases that docker was given)."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in TOOLS:
        (tools / name).symlink_to(shutil.which(name))
    (tools / "docker").write_text(DOCKER)
    (tools / "docker").chmod(0o755)
    calls = tmp_path / "docker.calls"

    def run(*filters: str, case_rc: int = 0):
        calls.write_text("")
        env = {
            "PATH": str(tools),
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "STUB_CALLS": str(calls),
            "STUB_CASE_RC": str(case_rc),
        }
        done = subprocess.run(
            [str(tools / "bash"), str(RUNNER), *filters],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        cases = [ln.split("/")[-1] for ln in calls.read_text().splitlines() if "run --rm" in ln]
        return done, cases

    return run


def test_a_filter_that_matches_no_case_is_no_pass(rig):
    done, cases = rig("5O")  # the letter O
    assert cases == [] and done.returncode == 2, done.stdout + done.stderr
    assert "no case ran, none matches: 5O" in done.stderr
    assert "green" not in done.stdout


def test_the_cases_that_ran_decide_the_exit_code(rig):
    done, cases = rig("00_", "53_")
    assert cases == ["00_hermetic_isolation.sh", "53_rest_recall_boosts_project.sh"]
    assert done.returncode == 0 and "all cases green" in done.stdout, done.stdout + done.stderr
    done, cases = rig("00_", case_rc=1)
    assert len(cases) == 1 and done.returncode == 1 and "1 case(s) failed" in done.stdout


def test_a_refused_run_still_removes_its_server_and_network(rig, tmp_path):
    rig("5O")
    calls = (tmp_path / "docker.calls").read_text().splitlines()
    (started,) = [n for n, call in enumerate(calls) if call.startswith("run -d --name ")]
    server = calls[started].split()[3]
    assert f"rm -f {server}" in calls[started:]
    assert calls[-1].startswith("network rm kb-hookrig-net-")
