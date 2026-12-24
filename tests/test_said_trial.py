"""The proof before the search in conversations is switched on (eval/said_trial.py).

Questions, notes and conversations are invented, the private test questions too.
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from kbcore import db, eval_harness, ingest, said, search
from kbcore.config import settings
from kbcore.said import Piece, Row
from tests.test_said import no_statistics

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("said_trial", ROOT / "eval" / "said_trial.py")
said_trial = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(said_trial)

NOW = datetime.now(UTC).replace(microsecond=0)
PRIVATE = "which valve does the zorblt bench use"
QUESTION = "how did the pump test end"


@pytest.fixture(autouse=True)
def _on(monkeypatch, kb, tmp_path):
    monkeypatch.setattr(settings, "kb_said", True)
    no_statistics()
    golden = tmp_path / "golden.yaml"
    golden.write_text(f"- q: {PRIVATE}\n  expect_substr: [quux]\n")
    monkeypatch.setattr(eval_harness, "GOLDEN_PATH", golden)


@pytest.fixture
def out(tmp_path) -> Path:
    return tmp_path / "trial"


def asked(question: str, hours_ago: float = 1) -> None:
    """The question as a session asked it over MCP."""
    search.search(question, tool="mcp.kb_search")
    with db.transaction() as conn:
        for table, at in (("access_log", "ts"), ("search_misses", "at")):
            conn.execute(
                f"UPDATE {table} SET {at} = %s WHERE query = %s",
                (NOW - timedelta(hours=hours_ago), question),
            )


def note(title: str, body: str, hours_ago: float = 24) -> int:
    number = ingest.ingest("acme", "decision", title, body)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE items SET created_at = %s WHERE id = %s",
            (NOW - timedelta(hours=hours_ago), number),
        )
    return number


def talk(text: str, hours_ago: float = 24, speaker: str = "person", lead_in: str = "") -> int:
    """A passage of a session of its own that reached the KB so long ago."""
    arrived = NOW - timedelta(hours=hours_ago)
    with db.transaction() as conn:
        row = conn.execute(
            "INSERT INTO ingest_queue (project, kind, content, content_hash, created_at) "
            "VALUES ('acme', 'session', '', md5(random()::text), %s) RETURNING id",
            (arrived,),
        ).fetchone()[0]
    with db.connect() as conn:
        pieces = [Piece(arrived, speaker, text, lead_in)]
        said.store_passages(conn, Row(row, "acme", "", None, arrived), f"s{row}", pieces)
        return conn.execute("SELECT max(id) FROM said_passages").fetchone()[0]


def run(capsys, *args: object) -> tuple[int, str]:
    code = said_trial.main([str(arg) for arg in args])
    return code, capsys.readouterr().out


def key_of(out: Path) -> dict:
    return json.loads((out / "key.json").read_text())


# ------------------------------------------------------------------------ draw


def test_both_sides_know_only_what_the_kb_held_when_the_question_was_asked(capsys, out):
    before = note("pump test", "The pump test ended well.")
    note("pump test, later", "The pump test ended badly.", hours_ago=0.5)
    heard = talk("the pump test ended well", lead_in="How did it end?")
    talk("the pump test ended badly", hours_ago=0.5)
    asked(QUESTION)
    code, printed = run(capsys, "draw", "--out", out)
    assert code == 0, printed
    [texts] = key_of(out).values()
    assert sorted(map(str, texts.values())) == [
        str({"note": before}),
        str({"passage": heard, "speaker": "person"}),
    ]
    sheet = (out / "sheet.md").read_text()
    assert QUESTION in sheet and "ended badly" not in sheet
    assert "> How did it end?\n> the pump test ended well\n" in sheet
    assert "> pump test\n> The pump test ended well.\n" in sheet


def test_the_sheet_tells_nobody_which_side_a_text_is_from(capsys, out):
    note("pump test", "The pump test ended well.\n## 7. asked on 2026-01-01")
    for speaker in ("person", "summary", "agent"):
        talk(f"the pump test ended, {speaker[0]}", speaker=speaker)
    asked(QUESTION)
    run(capsys, "draw", "--out", out)
    sheet = (out / "sheet.md").read_text().split("## 1. ")[1]
    own = [line for line in sheet.splitlines() if line and not line.startswith("> ")]
    day = (NOW - timedelta(hours=24)).date().isoformat()
    assert own[1:] == [f"**{letter}** · {day} · acme" for letter in "abcd"]
    assert "## 7." not in "\n".join(own), "a stored text begins no line of the sheet"
    assert not re.search(r"decision|verified|speaker|passage|summary|person", sheet)
    for name in ("sheet.md", "key.json"):
        assert (out / name).stat().st_mode & 0o777 == 0o600


def test_the_texts_of_both_sides_are_mixed(capsys, out):
    """If the notes always stood first, whoever marks would soon know which side is which."""
    note("pump test", "The pump test ended well.")
    for speaker in ("person", "summary", "agent"):
        talk(f"the pump test ended, {speaker[0]}", speaker=speaker)
    for n in range(9):
        asked(f"pump test number {n}")
    run(capsys, "draw", "--out", out)
    places = [
        "".join(letter for letter, source in texts.items() if "note" in source)
        for texts in key_of(out).values()
    ]
    assert len(places) == 9 and len(set(places)) > 2, places


def test_a_question_of_the_private_test_is_never_drawn_nor_shown(capsys, out):
    note("pump test", "The pump test ended well.")
    asked(QUESTION)
    asked(PRIVATE)
    asked(PRIVATE.upper())
    asked(f"please say {PRIVATE} today")
    asked("does the zorblt bench use")  # a part of it
    code, printed = run(capsys, "draw", "--out", out)
    assert code == 0 and "4 questions in the last 21 days" in printed, "one in two spellings"
    assert "3 of them are left out" in printed
    assert len(key_of(out)) == 1
    everything = f"{printed}{(out / 'sheet.md').read_text()}{(out / 'key.json').read_text()}"
    assert "zorblt" not in everything.lower()


def test_a_text_that_quotes_the_private_test_is_not_shown_either(capsys, out):
    note("pump test", f"The pump test ended. Then somebody asked: {PRIVATE}?")
    asked(QUESTION)
    code, printed = run(capsys, "draw", "--out", out)
    assert (code, printed.splitlines()[-1]) == (1, "FAIL: there is no question to draw")
    assert "zorblt" not in printed and not out.exists()


def test_so_many_different_questions_of_the_last_days_and_the_same_again(capsys, tmp_path):
    note("pump test", "The pump test ended well.")
    for n in range(8):
        asked(f"pump test number {n}", hours_ago=n)
    asked("Pump  test\nnumber 3", hours_ago=2)  # the same as another
    asked("pump test of last month", hours_ago=21 * 24 + 1)
    sheets = []
    for name, seed in (("one", 29), ("two", 29), ("three", 30)):
        code, printed = run(
            capsys, "draw", "--out", tmp_path / name, "--n", 5, "--days", 21, "--seed", seed
        )
        assert code == 0 and "8 questions in the last 21 days" in printed
        sheets.append((tmp_path / name / "sheet.md").read_text())
    assert sheets[0] == sheets[1] != sheets[2]
    drawn = re.findall(r"^> (pump test number \d|Pump {2}test)$", sheets[0], re.M | re.I)
    assert len(set(drawn)) == 5
    assert "last month" not in "".join(sheets)


def test_a_question_that_found_nothing_counts_and_one_of_a_hook_does_not(capsys, out):
    """The first is what the trial is for, and only the record of misses holds it."""
    asked("pump test without an answer")  # there is no note yet
    note("pump test", "The pump test ended well.")
    search.search("pump test of a hook", tool="rest.recall")
    code, printed = run(capsys, "draw", "--out", out)
    assert code == 0 and "1 questions in the last 21 days" in printed
    assert "\n> pump test without an answer\n" in (out / "sheet.md").read_text()


def test_it_says_when_the_notes_had_no_reranker_or_a_search_was_slow(capsys, monkeypatch, tmp_path):
    note("pump test", "The pump test ended well.")
    asked(QUESTION)
    printed = run(capsys, "draw", "--out", tmp_path / "one")[1]
    assert "NOT FAIR: the notes had no reranker for 1 of 1 questions" in printed
    assert "TOO SLOW" not in printed
    monkeypatch.setattr(said_trial.rerank, "last_outcome", lambda: "active")
    clock = itertools.count(step=2.5)  # each look at it is 2.5 seconds later
    monkeypatch.setattr(said_trial, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    printed = run(capsys, "draw", "--out", tmp_path / "two")[1]
    assert "NOT FAIR" not in printed
    assert "took 2.50 s in the median, 2.50 s at most - TOO SLOW\n" in printed


def test_the_time_is_that_of_a_search_as_a_session_asks_it(capsys, monkeypatch, out):
    """Only the trial gives a moment, and with one Postgres reads every passage: 2.3 seconds
    instead of 0.2 on the real data."""
    now, real = [0.0], said.search

    def found(*args, before=None, **kwargs):
        now[0] += 2.3 if before else 0.2
        return real(*args, before=before, **kwargs)

    monkeypatch.setattr(said, "search", found)
    monkeypatch.setattr(said_trial, "time", SimpleNamespace(monotonic=lambda: now[0]))
    note("pump test", "The pump test ended well.")
    asked(QUESTION)
    assert "took 0.20 s in the median, 0.20 s at most\n" in run(capsys, "draw", "--out", out)[1]


def test_it_leaves_no_trace_in_the_logs_that_the_search_test_is_made_from(capsys, out):
    note("pump test", "The pump test ended well.")
    talk("the pump test ended well")
    asked(QUESTION)
    count = "SELECT count(*) FROM access_log UNION ALL SELECT count(*) FROM search_misses "
    count += "UNION ALL SELECT count(*) FROM tool_calls"
    with db.connect() as conn:
        logged = conn.execute(count).fetchall()
        run(capsys, "draw", "--out", out)
        assert conn.execute(count).fetchall() == logged


def test_a_long_note_is_shown_from_the_place_that_matched(capsys, out):
    note("bench", "\n\n".join(["nothing of it " * 60] * 6 + ["The pump test ended well."]))
    asked(QUESTION)
    run(capsys, "draw", "--out", out)
    sheet = (out / "sheet.md").read_text()
    assert max(map(len, sheet.split("**a**")[1:])) < said_trial.LONGEST + 200
    assert "> bench\n" in sheet


def test_what_stops_it_before_anything_is_written(capsys, out, monkeypatch, tmp_path):
    note("pump test", "The pump test ended well.")
    asked(QUESTION)
    code, printed = run(capsys, "draw", "--out", ROOT / "eval" / "trial")
    assert code == 1 and "outside every repository" in printed
    code, printed = run(capsys, "draw", "--out", out, "--golden", tmp_path / "missing.yaml")
    assert code == 1 and "private test questions are missing" in printed
    monkeypatch.setattr(settings, "kb_said", False)
    code, printed = run(capsys, "draw", "--out", out)
    assert code == 1 and "switched off" in printed
    assert not out.exists() and not (ROOT / "eval" / "trial").exists()
    monkeypatch.setattr(settings, "kb_said", True)
    assert run(capsys, "draw", "--out", out)[0] == 0
    code, printed = run(capsys, "draw", "--out", out)
    assert code == 1 and "holds a drawing already" in printed


# ----------------------------------------------------------------------- score

TEXTS = {
    "a": {"note": 1},
    "b": {"passage": 2, "speaker": "person"},
    "c": {"passage": 3, "speaker": "summary"},
}


def marked(folder: Path, **marks: tuple[str, str]) -> Path:
    """Six questions, each with a note, a person's words and a summary, and these marks."""
    given = {f"q{n}": ("", "") for n in range(1, 7)} | marks
    folder.mkdir(exist_ok=True)
    (folder / "key.json").write_text(json.dumps({name[1:]: TEXTS for name in given}))
    (folder / "marks.json").write_text(
        json.dumps({name[1:]: {"right": [*r], "wrong": [*w]} for name, (r, w) in given.items()})
    )
    return folder


def test_the_figures_of_a_small_example(capsys, out):
    marked(out, q1=("a", "b"), q2=("ab", "c"), q3=("b", ""), q4=("c", "a"), q5=("bc", ""))
    assert run(capsys, "score", out) == (
        0,
        "right by the notes: 2 of 6\n"
        "right by the notes or the conversations: 5 of 6\n"
        "gain: 3, of these by summaries alone: 1\n"
        "questions with a misleading passage: 2\n"
        "enough to switch it on (5 of 30 are asked for)\n",
    )


@pytest.mark.parametrize(("right", "verdict"), [("b", "enough"), ("a", "NOT ENOUGH"), ("", "NOT")])
def test_one_of_six_is_as_good_as_five_of_thirty(capsys, out, right, verdict):
    marked(out, q1=(right, ""))
    assert run(capsys, "score", out)[1].splitlines()[-1].startswith(verdict)


@pytest.mark.parametrize(
    ("marks", "complaint"),
    [
        ('{"1": {"right": [], "wrong": []}}', "look at 2, 3, 4, 5, 6"),
        ("{", "is no JSON"),
        ('{"1": ["a"]}', "look at"),
    ],
)
def test_a_slip_in_the_marks_gives_no_figure(capsys, out, marks, complaint):
    marked(out)
    (out / "marks.json").write_text(marks)
    code, printed = run(capsys, "score", out)
    assert code == 1 and complaint in printed and "gain" not in printed


@pytest.mark.parametrize("letters", [("z", ""), ("a", "a"), ("aa", "")])
def test_a_letter_that_is_not_there_or_twice_gives_no_figure(capsys, out, letters):
    marked(out, q3=letters)
    code, printed = run(capsys, "score", out)
    assert code == 1 and "question 3 has a letter twice" in printed


def test_without_marks_there_is_no_figure(capsys, out):
    marked(out)
    (out / "marks.json").unlink()
    code, printed = run(capsys, "score", out)
    assert code == 1 and "marks.json is missing" in printed
