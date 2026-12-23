"""Proof for the guards that keep the suite off live things (tests/conftest.py).

A DB-touching test that forgets the ``kb``/``kb_schema`` fixture must NEVER run
SQL against the live ``public`` schema. The session-autouse ``_force_test_schema``
fixture guarantees the pointer is ``kb_test`` throughout the session, so this
test asserts it WITHOUT requesting any DB fixture (and touches no DB itself).

The same for the live language model and the owner's private test questions, and for a run
that has no database at all: it must not end green.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from kbcore import db, eval_harness
from kbcore.config import settings
from tests.conftest import DB_SKIP_REASON, DB_UP, TEST_OVERRIDES

REPO = Path(__file__).resolve().parents[1]


def test_schema_is_kb_test_without_any_db_fixture():
    assert settings.kb_db_schema == "kb_test"


def test_connect_refuses_a_missing_non_public_schema(monkeypatch):
    """The real closure of the isolation hole: db.connect() must RAISE (never fall
    through to public) when the configured non-public schema does not resolve —
    not merely leave settings.kb_db_schema flipped (which Postgres would silently
    ignore via the search_path public fallback)."""
    # conftest's probe: an own one is refused by the live-data guard, and this test then
    # skipped itself on every run.
    if not DB_UP:
        pytest.skip(DB_SKIP_REASON)
    monkeypatch.setattr(settings, "kb_db_schema", "kb_test_absent_schema_xyz")
    with pytest.raises(RuntimeError, match="does not resolve"):
        db.connect()


@pytest.mark.parametrize("host", ["http://127.0.0.2:11434", TEST_OVERRIDES["ollama_url"]])
def test_a_forgotten_model_stub_fails_the_test(host):
    """Nothing listens at either address: should the guard ever break, the call is refused and
    this test fails, but no model is loaded."""
    with pytest.raises(pytest.fail.Exception, match="stub it"):
        try:
            httpx.post(f"{host}/api/chat", json={}, timeout=2)
        except Exception:  # noqa: BLE001 — what a nightly step does with its errors
            pass


def test_the_private_test_questions_are_out_of_reach():
    assert eval_harness.load_golden() == []
    assert REPO not in eval_harness.GOLDEN_PATH.resolve().parents


NEEDS_FIXTURE = "def test_a(kb): pass\n"
NEEDS_MARK = """import pytest
from tests.conftest import DB_SKIP_REASON, DB_UP
@pytest.mark.skipif(not DB_UP, reason=DB_SKIP_REASON)
def test_a(): pass
"""
NEEDS_NOTHING = "def test_b(): pass\n"
UNREACHABLE = "postgresql://kb:invented@127.0.0.1:1/nowhere"
USES_THE_URL = f"""from kbcore.config import settings
def test_c(): assert settings.db_url == "{UNREACHABLE}"
"""


@pytest.mark.parametrize(
    ("tests", "env", "code", "reason"),
    [
        (NEEDS_FIXTURE + NEEDS_NOTHING, {}, 1, "no DB credentials"),
        (NEEDS_MARK, {}, 1, "no DB credentials"),
        (
            NEEDS_FIXTURE + USES_THE_URL,
            {"KB_TEST_DB_URL": UNREACHABLE},
            1,
            "test database not reachable",
        ),
        (NEEDS_FIXTURE, {"KB_TEST_DB_URL": "postgresql://kb@db/x"}, 1, "no DB credentials"),
        (NEEDS_FIXTURE, {"KB_TEST_ALLOW_NO_DB": "1"}, 0, "no DB credentials"),
        (NEEDS_NOTHING, {}, 0, None),
    ],
    ids=["fixture", "mark", "own-password", "no-password", "allowed", "hermetic"],
)
def test_a_run_without_its_database_does_not_end_green(tmp_path, tests, env, code, reason):
    """A pytest run of its own in a tree with this conftest and, like a git worktree, no .env."""
    (tmp_path / "tests").mkdir()
    shutil.copy(REPO / "tests" / "conftest.py", tmp_path / "tests")
    (tmp_path / "tests" / "__init__.py").touch()
    (tmp_path / "tests" / "test_one.py").write_text(tests)
    inherited = {k: v for k, v in os.environ.items() if not k.upper().startswith("KB_")}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-qq", "-p", "no:cacheprovider", "tests"],
        cwd=tmp_path,
        env={**inherited, "PYTHONPATH": str(REPO / "src"), **env},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == code, run.stdout + run.stderr
    assert ("1 test(s) did not run: " in run.stdout) is (reason is not None)
    assert reason is None or f"1 test(s) did not run: {reason}" in run.stdout
    assert "invented" not in run.stdout + run.stderr, "the password is not printed"
