"""What an open dialog asks, in a line or two for the phone (kbcore.dialog_note).

The scripts and the push are in tests/test_dialog_push.py.
"""

from __future__ import annotations

import pytest

from kbcore import dialog_note, tool_calls, turn_note
from kbcore.config import settings

ASK, PLAN = "AskUserQuestion", "ExitPlanMode"
QUESTION = {
    "question": "The export folder is nearly full, and 12 files in it are older than a year. "
    "Shall I delete the 12 old files now? Nothing else reads them.",
    "header": "Old exports",
    "options": [{"label": "Yes", "description": "They go to the trash. Is that fine?"}],
    "multiSelect": False,
}
OTHER = {"question": "Which disk?", "header": "Disk", "options": []}


@pytest.fixture(autouse=True)
def counted(monkeypatch) -> list[str]:
    names: list[str] = []
    monkeypatch.setattr(settings, "kb_turn_note_models", "big:12b")
    monkeypatch.setattr(tool_calls, "note", lambda name, *, failed: names.append(name))
    return names


def _asks(question: str, header: object = "") -> list[str]:
    return dialog_note.lines(ASK, {"questions": [{"question": question, "header": header}]})


def test_a_question_stands_behind_the_name_of_its_tab(counted):
    line = "Old exports: Shall I delete the 12 old files now?"
    assert dialog_note.lines(ASK, {"questions": [QUESTION]}) == [line]
    assert dialog_note.lines(ASK, {"questions": [QUESTION, OTHER]}) == [
        line,
        "and 1 more question",
    ]
    assert dialog_note.lines(ASK, {"questions": [QUESTION, OTHER, OTHER]})[1:] == [
        "and 2 more questions"
    ]
    assert counted == ["dialog_note"] * 3


@pytest.mark.parametrize(
    ("question", "header", "line"),
    [
        ("Which disk?", "Disk", "Which disk?"),  # the name says nothing new
        ("The new disk is here. Which one?", "", "The new disk is here. Which one?"),
        ("The new disk is here. Which one shall I use for the backups?", "", "Which one shall I"),
        ("Is it **urgent**? Then I start `sync/*` now. Or tonight?", "", "Then I start sync/* now"),
        (f"{'So many words. ' * 3}{'x' * 110}. Go on?", "Next", "Next: Go on?"),
        ("Tell me the port of the pump.", "Port", "Tell me the port of the pump."),
        ("Pick one\n- the red one\n- the blue one", "", "Pick one"),
        ("It stopped (see the log.) Shall I run the whole import again?", "", "Shall I run the"),
        ("Как быть?", "", "(see the session)"),  # the push server takes ASCII only
        ("The password is horsebattery. Is it right?", "Login", turn_note.LOGIN),
        ("The password is horsebattery. Shall I write it into the safe?", "", "Shall I write"),
        ("Is the password horsebattery, or was it battery7horse?", "Login", turn_note.LOGIN),
    ],
)
def test_the_line_says_what_is_asked(question, header, line):
    (said,) = _asks(question, header)
    assert said.startswith(line), said


def test_a_secret_and_a_long_question_do_not_reach_the_phone_whole():
    (said,) = _asks(f"Shall I use ghp_{'0' * 36} for the upload?")
    assert "ghp_0" not in said
    (said,) = _asks(f"Shall I go on with {'the copy of disk 1, ' * 10}and then stop?")
    assert len(said) <= turn_note.LINE_MAX and said.endswith("...")


@pytest.mark.parametrize(
    ("plan", "line"),
    [
        (
            "# Move the `import` to the new disk\n\n1. Stop it.\n2. Copy.",
            "Plan to approve: Move the import to the new disk",
        ),
        ("Copy the files first. Then stop.", "Plan to approve: Copy the files first."),
        ("Сначала копия", "Plan to approve: (see the session)"),
    ],
)
def test_a_plan_is_named_by_its_first_line(plan, line):
    assert dialog_note.lines(PLAN, {"plan": plan, "planFilePath": "/tmp/p.md"}) == [line]


def test_switched_off_nothing_is_said(monkeypatch, counted):
    monkeypatch.setattr(settings, "kb_turn_note_models", " ")
    assert dialog_note.lines(ASK, {"questions": [QUESTION]}) == []
    assert counted == []


@pytest.mark.parametrize(
    ("tool", "given"),
    [
        ("Bash", {"questions": [QUESTION]}),
        (ASK, None),
        (ASK, [QUESTION]),
        (ASK, {}),
        (ASK, {"questions": "Shall I?"}),
        (ASK, {"questions": []}),
        (ASK, {"questions": [5, None]}),
        (ASK, {"questions": [{"question": 5}]}),
        (ASK, {"questions": [{"question": "```\ncode\n```", "header": "Code"}]}),
        (PLAN, {}),
        (PLAN, {"plan": ["a"]}),
        (PLAN, {"plan": "---"}),
    ],
)
def test_a_dialog_without_words_has_no_line(tool, given, counted):
    assert dialog_note.lines(tool, given) == []
    assert counted == []
