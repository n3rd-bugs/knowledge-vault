"""scripts/trial_checks.py: what it makes of answers that a healthy copy does not give.

The healthy ones, with the real services, are in tests/test_trial.py.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from tests.trial_rig import REPO

_SPEC = importlib.util.spec_from_file_location("trial_checks", REPO / "scripts/trial_checks.py")
checks = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(checks)

PRIVATE = "The gearbox is oiled weekly"
TRACEBACK = f"""INFO:     Started server process [7]
Traceback (most recent call last):
  File "/home/acme/kb/repo/src/kbcore/ingest.py", line 41, in ingest
    row = conn.execute(sql)
          ^^^^^^^^^^^^^^^^^
  File "/venv/lib/python3.12/site-packages/psycopg/connection.py", line 9, in execute
    raise ex
psycopg.errors.NotNullViolation: null value in column "title"
DETAIL:  Failing row contains (7, {PRIVATE}).
"""


@pytest.fixture(autouse=True)
def nobody_is_asked(monkeypatch):
    """The ports in the settings are those of the live services."""

    def refuse(*args: object, **kw: object) -> None:
        raise AssertionError(f"asked {args}")

    monkeypatch.setattr(checks, "ask", refuse)
    monkeypatch.setattr(checks, "_failed", [])


@pytest.fixture
def printed(capsys):
    def lines() -> list[str]:
        shown = capsys.readouterr()
        assert PRIVATE not in shown.out + shown.err
        return shown.out.splitlines()

    return lines


def _program(monkeypatch, *outputs: tuple[int, str, str]) -> None:
    """What the programs that a check starts give back, one after the other."""
    left = list(outputs)
    monkeypatch.setattr(
        checks.subprocess,
        "run",
        lambda command, **kw: subprocess.CompletedProcess(command, *left.pop(0)),
    )


def test_an_error_is_told_by_its_class_and_place_only():
    assert checks.why(TRACEBACK) == "NotNullViolation at src/kbcore/ingest.py:41"
    twice = TRACEBACK + "\nDuring handling of the above exception, another exception occurred:\n\n"
    twice += 'Traceback (most recent call last):\n  File "/x/eval/run_eval.py", line 3\nKeyError\n'
    assert checks.why(twice) == "KeyError at eval/run_eval.py:3"
    assert checks.why("") == checks.why(f"/usr/bin/python: {PRIVATE}") == "an error"


@pytest.mark.parametrize(
    ("out", "expected"),
    [
        (
            "hit@5: 0.9500 -> 0.9000\nMRR: 0.8000 -> 0.7499\n",
            ["ok|search test, hit@5|0.9500|0.9000", "failed|search test, MRR|0.8000|0.7499"],
        ),
        (
            "hit@5: 0.9100   MRR: 0.8000\n",
            ["skipped|search test||hit@5: 0.9100, MRR: 0.8000, nothing to compare with"],
        ),
        ("golden set is empty\n", ["skipped|search test||no questions"]),
    ],
)
def test_the_search_test_fails_only_when_it_fell_far(monkeypatch, printed, out, expected):
    _program(monkeypatch, (0, out, ""))
    checks.search_test()
    assert printed() == expected


ALONE = """\
case  rank  status
   1  1     ok
   2  -     ok
  67  MISS  FAIL (expected)
 104  3     FAIL (absent; top)
hit@5: 0.9100   MRR: 0.8000
rerank: active {active} / fallback {fallback} / off {off}
no clean nightly report of these questions to compare with
"""


@pytest.mark.parametrize(
    ("active", "fallback", "off", "said"),
    [
        (104, 0, 0, []),
        (100, 3, 1, ["  4 of 104 questions had no reranker, which costs hits"]),
        (0, 0, 104, ["  104 of 104 questions had no reranker, which costs hits"]),
    ],
)
def test_a_search_test_without_a_report_names_what_failed(
    monkeypatch, capsys, active, fallback, off, said
):
    out = ALONE.format(active=active, fallback=fallback, off=off)
    _program(monkeypatch, (0, out, ""))
    checks.search_test()
    shown = capsys.readouterr().err.splitlines()
    assert shown == [
        "  running the search test",
        "  question #67: FAIL",
        "  question #104: FAIL",
        *said,
    ]


def test_with_a_report_only_the_changed_questions_are_named(monkeypatch, capsys):
    changed = "  #67: MISS -> 4, FAIL -> ok\nhit@5: 0.9100 -> 0.9200\nMRR: 0.8000 -> 0.8100\n"
    _program(monkeypatch, (0, ALONE.format(active=104, fallback=0, off=0) + changed, ""))
    checks.search_test()
    assert capsys.readouterr().err.splitlines()[1:] == ["  question #67: MISS -> 4, FAIL -> ok"]


def test_a_search_test_that_ends_with_an_error(monkeypatch, printed):
    _program(monkeypatch, (1, f"FAIL: {PRIVATE}", ""), (1, "", TRACEBACK))
    checks.search_test()
    checks.search_test()
    assert printed() == [
        "failed|search test||a slip in the question file",
        "failed|search test||NotNullViolation at src/kbcore/ingest.py:41",
    ]


@pytest.fixture
def night(monkeypatch, tmp_path, printed):
    """A short night that left these reports, the newest last."""

    def run(*metas: dict, code: int = 0, age: timedelta = timedelta(0)) -> list[str]:
        monkeypatch.setattr(checks, "LOGS", tmp_path)
        _program(monkeypatch, (code, "", ""))
        written = (datetime.now(UTC) + timedelta(seconds=1) - age).isoformat()
        reports = [{"meta": meta, "created_at": written} for meta in metas]
        monkeypatch.setattr(checks, "rest", lambda path, **kw: reports)
        checks.short_night(10)
        return printed()

    return run


def test_a_short_night_is_judged_by_its_own_report(night):
    steps = {"drain": 1.0, "digest": 0.1, "report": 0.1}
    good = {"consolidation": True, "step_secs": steps}
    assert night(good) == ["ok|short night||3 of 3 steps"]
    assert night(good | {"steps_failed": ["digest"]}) == ["failed|short night||2 of 3 steps"]
    # A report of another kind, and the live one of last night, say nothing about this pass.
    assert night({"weekly": True}) == ["failed|short night||an error"]
    assert night(good, age=timedelta(hours=9)) == ["failed|short night||an error"]
    assert night(good, code=1) == ["failed|short night||an error"]


def test_a_short_night_without_an_end_is_stopped(monkeypatch, tmp_path, printed):
    def hang(command, timeout, **kw):
        assert timeout == 30 * 60
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(checks, "LOGS", tmp_path)
    monkeypatch.setattr(checks.subprocess, "run", hang)
    checks.short_night(10)
    assert printed() == ["failed|short night||not done after 30 minutes"]


def test_a_second_run_of_the_migrations_must_find_nothing(monkeypatch, printed):
    _program(monkeypatch, (0, "applied 031_x\n", ""), (0, "applied 031_x\n", ""))
    assert not checks.migrate()
    _program(monkeypatch, (0, "applied 031_x\n", ""), (0, "no pending migrations\n", ""))
    assert checks.migrate()
    _program(monkeypatch, (1, "", TRACEBACK))
    assert not checks.migrate()
    assert printed() == [
        "failed|migrations||1 applied",
        "ok|migrations||1 applied",
        "failed|migrations||NotNullViolation at src/kbcore/ingest.py:41",
    ]


def _answers(monkeypatch, notes: int, *, found: int, near: int, header: dict | None = None):
    """The service of a vault with so many notes. Gives back the notes that were asked for."""
    asked: list[int] = []
    items = [
        {
            "item_id": n,
            "title": PRIVATE,
            "status": "active",
            "type": "decision",
            "created_at": f"2026-12-{n + 1:02}",
        }
        for n in range(notes)
    ]

    def ask(service: str, path: str, **kw: object):
        assert service == "kbrest"
        if path.startswith("/api/projects"):
            body: list = [{"name": "acme"}]
        elif path.startswith("/api/timeline"):
            body = [{**item, "type": "summary"} for item in items] + items
        elif path.startswith("/api/similar/"):
            asked.append(int(path.rpartition("/")[2]))
            body = [{"item_id": 99}] if asked[-1] < near else []
        else:
            body = items[:found]
        return 200, header or {}, json.dumps(body).encode()

    monkeypatch.setattr(checks, "ask", ask)
    return asked


@pytest.mark.parametrize(
    ("notes", "found", "near", "verdicts"),
    [
        (5, 5, 5, ["ok", "ok"]),
        (5, 3, 3, ["ok", "ok"]),
        (5, 2, 2, ["failed", "failed"]),
        (4, 2, 2, ["failed", "failed"]),  # a half is not more than half
        (1, 1, 0, ["ok", "skipped"]),  # the only note there is has no neighbour
        (9, 9, 9, ["ok", "ok"]),
    ],
)
def test_more_than_half_of_the_newest_notes_must_be_found(
    monkeypatch, printed, notes, found, near, verdicts
):
    asked = _answers(monkeypatch, notes, found=found, near=near)
    assert checks.check_notes() is True
    rows = [line.split("|") for line in printed() if not line.startswith("first-answer|")]
    assert [row[0] for row in rows] == [*verdicts, "ok"]
    assert asked == list(range(notes))[::-1][:5], "the newest first, and five at most"


def test_a_search_without_the_model_and_a_vault_without_a_note(monkeypatch, printed):
    _answers(monkeypatch, 3, found=3, near=3, header={"X-KB-Search-Note": "by words"})
    assert checks.check_notes() is False
    assert printed()[-1] == "skipped|search by meaning||off"
    _answers(monkeypatch, 0, found=0, near=0)
    assert checks.check_notes() is False
    assert printed() == ["failed|notes found by title||there is no note"]


def test_an_open_door_is_a_failure(monkeypatch, printed):
    def ask(service: str, path: str, *, token: bool = True, **kw: object):
        if service == "kbweb":
            return 302, {"Location": "http://127.0.0.1/login"}, b""
        return (200 if token or service == "kbmcp" else 401), {}, b"[]"

    monkeypatch.setattr(checks, "ask", ask)
    checks.check_doors()
    assert printed() == ["failed|closed without the token||NO", "ok|open with the token||yes"]


def test_services_that_should_run_and_do_not_are_named(monkeypatch, capsys):
    """rescue.sh runs it without --start, and stops at its exit code."""
    monkeypatch.setattr(checks, "START_SECONDS", 0)
    monkeypatch.setattr(checks.sys, "argv", ["trial_checks.py"])
    assert checks.main() == 1
    shown = capsys.readouterr()
    assert shown.out == "failed|services answer||0 of 3\n"
    assert shown.err.splitlines() == [
        f"  {name} does not answer" for name in ("kbrest", "kbmcp", "kbweb")
    ]


def test_importing_it_leaves_the_log_alone():
    assert checks.logging.root.manager.disable == 0
