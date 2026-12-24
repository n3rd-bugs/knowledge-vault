"""The last words of each session, kept as the pieces of its transcript arrive.

The records have the shapes of real ones; the words are invented."""

from __future__ import annotations

import json
import signal
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from kbcore import db, ingest_queue, queue_enqueue, scope, session_state
from kbcore.config import Settings, settings
from kbcore.errors import InvalidOperation
from kbcore.models import FlushStamp
from kbcore.session_question import question
from kbcore.session_state import read_piece

ACME = "acme-web"
SID = "0a1b2c3d-0000-4000-8000-000000000001"
COPY = "0a1b2c3d-0000-4000-8000-000000000002"
FAKE = "ghp_" + "0" * 36
START = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
ASK = "Which port should the pump service use?"


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(settings, "kb_status_days", 3)


# ------------------------------------------------------ records, pieces, rows


def minute(n: float) -> datetime:
    return START + timedelta(minutes=n)


def record(kind: str, blocks: list | str, n: float | None, **more) -> dict:
    stamp = {} if n is None else {"timestamp": minute(n).isoformat().replace("+00:00", "Z")}
    return {"type": kind, "message": {"role": kind, "content": blocks}, **stamp, **more}


def typed(text: str, n: float | None = 0, **more) -> dict:
    return record("user", [{"type": "text", "text": text}], n, **more)


def says(text: str, n: float | None = 1, **more) -> dict:
    return record("assistant", [{"type": "text", "text": text}], n, **more)


def calls(name: str, n: float | None = 2, id_: str = "toolu_1", **given) -> dict:
    return record("assistant", [{"type": "tool_use", "id": id_, "name": name, "input": given}], n)


def result(n: float | None = 3, id_: str = "toolu_1", **more) -> dict:
    block = {"type": "tool_result", "tool_use_id": id_, "content": "TOOL OUTPUT"}
    return record("user", [block], n, **more)


def refusal(n: float = 3) -> dict:
    words = "The user doesn't want to proceed with this tool use."
    block = {"type": "tool_result", "tool_use_id": "toolu_1", "content": words, "is_error": True}
    return record("user", [block], n, toolUseResult=words)


def asks(*questions: str, n: float = 2) -> dict:
    given = [{"question": q, "header": "Port", "options": []} for q in questions]
    return calls("AskUserQuestion", n, questions=given)


def answers(question: str, answer: str, n: float = 3) -> dict:
    given = {"questions": [{"question": question}], "answers": {question: answer}}
    return result(n, toolUseResult=given)


def piece(*records: dict) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in records)


def machine(name: str = f"{ACME}@laptop-1", project: str = ACME):
    allowed = frozenset({project})
    return scope.use_principal(
        scope.Principal(name=name, read_projects=allowed, write_projects=allowed)
    )


def send(*records: dict | str, sid: str = SID, project: str = ACME, **more):
    text = records[0] if isinstance(records[0], str) else piece(*records)
    with machine(more.pop("sender", f"{project}@laptop-1"), project):
        return ingest_queue.enqueue(project, text, source_uri=f"session:{sid}", **more)


def states() -> dict[tuple[str, str], dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT project, session, machine, title, first_words, last_at, answer, asks, "
            "went_on_at FROM session_states"
        ).fetchall()
    keys = ("machine", "title", "first_words", "last_at", "answer", "asks", "went_on_at")
    return {
        (r[0], r[1].removeprefix("session:")): dict(zip(keys, r[2:], strict=True)) for r in rows
    }


def state(sid: str = SID, project: str = ACME) -> dict:
    return states()[(project, sid)]


def queued() -> int:
    with db.connect() as conn:
        return conn.execute("SELECT count(*) FROM ingest_queue").fetchone()[0]


# ------------------------------------------------------------ what is kept


def test_one_row_per_session_and_the_next_piece_replaces_it(kb):
    send(
        typed("Please move the pump service to port 9090."),
        says("## Moved\nThe **pump service** runs on\nport 9090."),
    )
    assert states() == {
        (ACME, SID): {
            "machine": "laptop-1",
            "title": "",
            "first_words": "Please move the pump service to port 9090.",
            "last_at": minute(1),
            "answer": "Moved The pump service runs on port 9090.",
            "asks": "",
            "went_on_at": None,
        }
    }
    send(
        {"type": "custom-title", "customTitle": "Pump service", "sessionId": SID},
        typed("And the tests?", 5),
        says("All 12 tests pass. Shall I push it?", 6),
    )
    assert states() == {
        (ACME, SID): {
            "machine": "laptop-1",
            "title": "Pump service",
            "first_words": "Please move the pump service to port 9090.",
            "last_at": minute(6),
            "answer": "All 12 tests pass. Shall I push it?",
            "asks": "All 12 tests pass. Shall I push it?",
            "went_on_at": None,
        }
    }


def test_an_older_piece_and_one_that_is_sent_twice_change_nothing(kb):
    new = piece(typed("And now?", 10), says("Now it is green.", 11))
    assert send(new).id is not None
    kept = states()
    assert send(typed("Go."), says("I go on. Is that all right?", 2)).id is not None
    assert send(new).id is None
    assert states() == kept
    assert queued() == 2


def test_a_piece_that_ends_at_the_same_moment_counts(kb):
    """A piece can end between an answer and the dialog that comes with it."""
    send(typed("Go."), says("One thing first.", 5))
    send(asks(ASK, n=5))
    assert (state()["asks"], state()["answer"]) == (ASK, "One thing first.")


def test_a_name_from_the_transcript_stays_until_there_is_a_newer_one(kb):
    made = {"type": "ai-title", "aiTitle": "Port of the pump service"}
    given = {"type": "custom-title", "customTitle": "Pump service"}
    send(made, says("One."))
    assert state()["title"] == "Port of the pump service"
    send(given, made, says("Two.", 2))
    assert state()["title"] == "Pump service"
    send(says("Three.", 3))
    assert state()["title"] == "Pump service"
    send({"type": "custom-title", "customTitle": "Pumps"}, says("Four.", 4))
    assert state()["title"] == "Pumps"


def test_a_session_at_work_shows_when_it_last_did_something(kb):
    send(says("I run the tests."), calls("Bash", 2))
    send(calls("Bash", 5), result(9))
    row = state()
    assert row["last_at"] == minute(9)
    assert row["answer"] == "I run the tests."


def test_what_the_editor_adds_is_not_the_first_words(kb):
    opened = "<ide_opened_file>The user opened /srv/acme/a.py in the IDE.</ide_opened_file>\n"
    send(typed(opened + "Why is the start page empty?"), says("Its data is missing."))
    assert state()["first_words"] == "Why is the start page empty?"


@pytest.mark.parametrize(
    ("sender", "box", "shown"),
    [
        (f"{ACME}@laptop-1", "other-name", "laptop-1"),
        ("owner", "server-1", "server-1"),
        ("owner", None, ""),
    ],
)
def test_the_machine_is_the_one_that_the_token_proves(kb, sender, box, shown):
    text = piece(says("Done."))
    size = len(text.encode())
    stamp = FlushStamp(offset=0, bytes=size, size=size, box=box)
    send(text, sender=sender, flush=stamp)
    assert state()["machine"] == shown


# ------------------------------------------------- whose words are the session's


NOTICE = (
    "<task-notification>\n<summary>Agent finished</summary>\n"
    "<result>AGENT REPORT</result>\n</task-notification>"
)
NOT_ITS_OWN = [
    says("AGENT WORDS. Shall I?", 9, isSidechain=True),
    typed("AGENT ORDER", 9, isSidechain=True),
    typed("SKILL TEXT", 9, isMeta=True),
    says("HIDDEN WORDS", 9, isMeta=True),
    typed("SUMMARY OF ALL. Shall I?", 9, isCompactSummary=True),
    typed(NOTICE, 9),
    typed("PEER WORDS?", 9, origin={"kind": "peer"}),
    typed("<command-name>/compact</command-name>", 9),
    typed("[Request interrupted by user]", 9),
    says("API ERROR", 9, isApiErrorMessage=True),
    result(9),
    {"type": "attachment", "attachment": {"type": "hook_success", "content": "RECALL"}},
    {"type": "last-prompt", "lastPrompt": "BOOKKEEPING"},
]


@pytest.mark.parametrize("other", NOT_ITS_OWN)
def test_words_of_others_never_pass_for_those_of_the_session(kb, other):
    assert send(other, sid=COPY).id is not None
    assert states() == {}, "no row for a piece in which the session itself said nothing"

    send(typed("Go."), says("All is green. Shall I push it?"))
    kept = states()
    assert send(other, other).id is not None
    assert states() == kept, "and an existing row stays as it is"


def test_nor_do_they_when_they_stand_among_its_own(kb):
    send(typed("Go."), *NOT_ITS_OWN, says("All is green."), *NOT_ITS_OWN)
    row = state()
    assert (row["first_words"], row["answer"], row["asks"]) == ("Go.", "All is green.", "")


# ------------------------------------------------------------- does it wait?


@pytest.mark.parametrize("name", ["AskUserQuestion", "ExitPlanMode"])
def test_an_open_dialog_waits_until_it_is_answered(kb, name):
    dialog = asks(ASK) if name == "AskUserQuestion" else calls(name, 2, plan="# Plan\nUse 9090.")
    send(typed("Go."), says("One thing first."), dialog)
    shown = {"AskUserQuestion": ASK, "ExitPlanMode": "Is this plan all right? Plan Use 9090."}
    assert state()["asks"] == shown[name]
    assert state()["answer"] == "One thing first."
    send(result(3), says("Then I start.", 4))
    assert state()["asks"] == ""


def test_a_dialog_that_was_refused_waits_no_more(kb):
    """The piece with the dialog was sent while nobody was there; the refusal comes alone."""
    send(typed("Go."), says("One thing first."), asks(ASK))
    assert state()["asks"] == ASK
    send(result(20, "toolu_2"))
    assert state()["asks"] == ASK, "another tool of the same message has ended"
    send(refusal(30), typed("[Request interrupted by user for tool use]", 30))
    assert (state()["asks"], state()["answer"]) == ("", "One thing first.")
    assert state()["last_at"] == minute(30)


@pytest.mark.parametrize(
    ("after", "open_"),
    [
        ([], True),
        ([typed(NOTICE, 9)], True),
        ([calls("Bash", 9, "toolu_2")], True),  # in the same message
        ([calls("Bash", 9, "toolu_2"), result(10, "toolu_2")], True),
        ([refusal()], False),
        ([result(3)], False),
        ([answers(ASK, "9090")], False),
        ([typed("Take 9090.", 9)], False),
        ([says("I take 9090.", 9)], False),
    ],
)
def test_what_ends_a_dialog(after, open_):
    assert read_piece(piece(typed("Go."), asks(ASK), *after)).asks == (ASK if open_ else "")


def test_a_dialog_with_several_questions_shows_them_from_the_first_on():
    first, second = "Which port? " + "It must be free. " * 12, "Which name?"
    shown = read_piece(piece(asks(first, second))).asks
    assert shown.startswith("Which port? It must be free.") and shown.endswith("…")
    assert len(shown) <= 200
    assert read_piece(piece(asks("Which port?", second))).asks == "Which port? Which name?"


@pytest.mark.parametrize("given", [{}, {"questions": None}, {"questions": [7, {"question": 1}]}])
def test_a_dialog_of_an_unknown_shape_still_waits(given):
    assert read_piece(piece(calls("AskUserQuestion", **given))).asks


@pytest.mark.parametrize(
    ("answer", "asked"),
    [
        ("All is green. Shall I push it now?", "All is green. Shall I push it now?"),
        ("Done.\n\n**Shall I push it now?**", "Shall I push it now?"),
        ("Done.\n\n(Shall I push it now?)", "(Shall I push it now?)"),
        ("Shall I push it? It is one commit.", "Shall I push it?"),
        ("- Shall I push it?", "Shall I push it?"),
        ("Shall I take port 9090 - the free one?", "Shall I take port 9090 - the free one?"),
        ("Is a + b the same as 2 * c?", "Is a + b the same as 2 * c?"),
        ("```acme``` is its name. Shall I push it?", "```acme``` is its name. Shall I push it?"),
        ("کیا میں اسے بھیج دوں؟", "کیا میں اسے بھیج دوں؟"),
        ("要我现在推送吗？如果是，我需要令牌。", "要我现在推送吗？"),
        # What stands below a question belongs to it, and so do questions below a heading.
        ("Which port?\n\n1. 9090\n2. 9191, which is free", "Which port?"),
        ("Which port?\n- 9090\n  (free)\n- 9191", "Which port?"),
        ("Which one?\n\n| Port | Free? |\n|---|---|\n| 9090 | yes |", "Which one?"),
        ("Shall I run this?\n\n```bash\ncurl http://x/?a=1 # why?\n```", "Shall I run this?"),
        ("Shall I add this?\n\n````md\n```sh\nmake\n```\nIs it on?\n````", "Shall I add this?"),
        ("Shall I add this?\n\n```md\n```sh\nIs it on?\n```\n```", "Shall I add this?"),
        ("Shall I add this?\n~~~\n```\nIs it on?\n~~~", "Shall I add this?"),
        ("Two things:\n1. Port 9090? Free.\n\n2. Push? One commit.", "1. Port 9090? 2. Push?"),
        # A remark may follow, but only one.
        ("Shall I push it?\n\nUntil then I leave it alone.", "Shall I push it?"),
        ("Which port?\n- 9090\n- 9191\n\nI would take 9090.", "Which port?"),
        ("Shall I push it?\n\nI pushed it.\n\nAll is green.", ""),
        # No question to the reader.
        ("All is green.", ""),
        ("", ""),
        ("It is at http://acme.example.com/?page=2", ""),
        ("The rule is now `a?` and `(b ? c : d)`.", ""),
        ("## What was wrong?\nThe lock.\n\nAll is green.", ""),
        ("Here is the letter.\n\n> Can you send the file?\n> Thanks!", ""),
        ("| Test | Passed? |\n|---|---|\n| one | yes |", ""),
        ("```\nIs it on? \n```", ""),
        ("---", ""),
    ],
)  # fmt: skip
def test_which_answers_ask_their_reader_something(answer, asked):
    assert question(answer) == asked
    if answer:
        assert read_piece(piece(says(answer))).asks == asked


@pytest.mark.parametrize(
    ("after", "waits"),
    [
        ([], True),
        ([typed(NOTICE, 9), typed("[Request interrupted by user]", 9)], True),
        ([typed("AGENT ORDER", 9, isSidechain=True)], True),
        ([calls("Bash", 9)], False),
        ([result(9)], False),
        ([typed("Yes, push it.", 9)], False),
        ([typed("No.", 9), says("Then I leave it.", 10)], False),
    ],
)
def test_a_question_waits_only_while_nothing_came_after_it(after, waits):
    found = read_piece(piece(typed("Go."), says("Shall I push it?"), *after))
    assert found.asks == ("Shall I push it?" if waits else "")


def test_a_long_question_keeps_its_end():
    answer = "The pump service is moved and all is green. " * 8 + "Shall I push it now?"
    shown = read_piece(piece(says(answer))).asks
    assert shown.startswith("…") and shown.endswith("all is green. Shall I push it now?")
    assert len(shown) <= 200


# ------------------------------------------------------------ copies (forks)


def copied(rec: dict) -> dict:
    return rec | {"forkedFrom": {"sessionId": SID, "messageUuid": "m1"}}


def test_a_copy_that_goes_on_ends_the_waiting_of_its_original(kb):
    talk = [typed("Go."), says("Shall I push it?")]
    send(*talk)
    send(*[copied(r) for r in talk], sid=COPY)
    assert list(states()) == [(ACME, SID)], "copied words are not those of the copy"

    send(*[copied(r) for r in talk], typed("Yes, push it.", 20), says("Pushed.", 21), sid=COPY)
    assert state(COPY)["first_words"] == "Yes, push it."
    assert state(COPY)["answer"] == "Pushed."
    assert state(SID)["went_on_at"] == minute(21)
    assert (state(SID)["last_at"], state(SID)["asks"]) == (minute(1), "Shall I push it?")

    send(typed("What about the tests?", 30), says("Shall I run them?", 31))
    assert state(SID)["last_at"] == minute(31) > state(SID)["went_on_at"]
    send(*[copied(r) for r in talk], says("An older copy.", 5), sid=COPY[:-1] + "3")
    assert state(SID)["went_on_at"] == minute(21), "the time never goes back"


def hook_says_copy(text: str, of: str = SID) -> FlushStamp:
    size = len(text.encode())
    return FlushStamp(offset=900, bytes=size, size=900 + size, branch_of=of[:8])


def test_a_copy_that_only_the_hook_knows_does_the_same(kb):
    """Its records have no mark, and the hook sends no more than its own part (kb_branch_seed)."""
    send(typed("Go."), says("Shall I push it?"))
    send(says("Shall I sell it?"), sid="1" + SID[1:])
    text = piece(typed("Yes, push it.", 20), says("Pushed. Shall I go on?", 21))
    send(text, sid=COPY, flush=hook_says_copy(text))
    assert state(SID)["went_on_at"] == minute(21)
    assert state(COPY)["went_on_at"] is None, "though its id begins like that of its original"
    assert state("1" + SID[1:])["went_on_at"] is None


def test_the_beginning_of_an_id_must_be_long_enough_to_name_one_session(kb):
    """The hook sends eight characters. With one, a sender ended the waiting of many sessions."""
    send(typed("Go."), says("Shall I push it?"))
    text = piece(typed("Go on.", 20), says("Done.", 21))
    short = hook_says_copy(text).model_copy(update={"branch_of": SID[:1]})
    send(text, sid=COPY, flush=short)
    assert state(SID)["went_on_at"] is None


def test_a_copy_in_another_project_changes_nothing_there(kb):
    send(typed("Go."), says("Shall I push it?"))
    send(copied(says("Shall I push it?")), says("Pushed.", 20), sid=COPY, project="globex")
    text = piece(says("Pushed as well.", 25))
    send(text, sid=COPY, project="globex", flush=hook_says_copy(text))
    assert state(SID)["went_on_at"] is None


def test_the_same_session_under_another_project_is_a_row_of_its_own(kb):
    """A machine's token writes its own project only, whatever session it names."""
    send(typed("Go."), says("Shall I push it?"))
    kept = state()
    send(says("Something else.", 30), project="globex")
    assert state() == kept
    assert state(project="globex")["answer"] == "Something else."


# ---------------------------------------------------------------- no secrets


def test_a_secret_is_neither_kept_nor_cut_in_two(kb):
    send(
        {"type": "custom-title", "customTitle": f"Token {FAKE}"},
        typed(f"Use {FAKE} for it."),
        says(f"It works with {FAKE}. Shall I keep {FAKE}?"),
    )
    assert "ghp_" not in str(states()) and state()["asks"].endswith("?")
    # Without the scrub at the door: the text is cut after a scrub of its own.
    for before in range(255, 302):
        cut = read_piece(piece(says("x" * before + " " + FAKE + " and more. " * 9)))
        assert "ghp_" not in cut.answer and len(cut.answer) <= 300
    long = read_piece(piece(says(f"{FAKE} " + "word " * 35 + "Shall I?")))
    assert "0" not in long.asks


def test_a_text_is_cut_at_a_word():
    found = read_piece(piece(typed("Please move it. " * 9), says("One two three. " * 40)))
    assert found.answer.endswith((" One…", " two…", " three.…")) and len(found.answer) <= 300
    assert found.first_words.endswith(("Please…", "move…", "it.…")) and len(found.first_words) <= 80
    for length, shown in ((300, "x" * 300), (301, "x" * 299 + "…"), (400, "x" * 299 + "…")):
        assert read_piece(piece(says("x" * length))).answer == shown
    for length, shown in ((199, "x" * 199 + "?"), (200, "…" + "x" * 198 + "?")):
        assert read_piece(piece(says("x" * length + "?"))).asks == shown


def test_signs_that_steer_a_terminal_are_not_kept():
    text = json.dumps(says("\x1b[31mRed\x07 \u202eback \ud834 👩\u200d💻"))  # with escapes
    found = read_piece(text)
    assert found.answer == "\ufffd[31mRed\ufffd \ufffdback \ufffd 👩\u200d💻"


# ------------------------------------------- the arrival must not suffer from it


def failing(*_a, **_kw):
    raise RuntimeError("no")


@contextmanager
def at_most(seconds: float):
    """Fails what takes longer, and stops it: else it would hold up the tests as well."""

    def late(*_a):
        raise AssertionError(f"took more than {seconds} s")

    usual = signal.signal(signal.SIGALRM, late)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, usual)


@pytest.mark.parametrize(
    "text",
    [
        piece(typed("Go.")) + '{"type":"assistant","mess',
        "no transcript at all",
        piece({"type": "assistant"}, {"type": "user", "message": "x"}, {"forkedFrom": 7}),
        piece(record("assistant", [], 1), record("user", [None, 7], 2)),
        piece(record("assistant", "Plain text.", 1, timestamp=["odd"])),
        piece(typed("Go."), {"type": "custom-title", "customTitle": 7}, {"aiTitle": ["x"]}),
    ],
)
def test_a_piece_of_any_shape_is_stored(kb, caplog, text):
    assert send(text) == ingest_queue.EnqueueResult(1, requeued=False)
    assert not caplog.records


def test_a_time_that_is_missing_or_wrong(kb):
    text = piece(says("Done.", None))
    size = len(text.encode())
    before = datetime.now(UTC)
    send(text, flush=FlushStamp(offset=0, bytes=size, size=size, mtime=int(minute(7).timestamp())))
    assert state()["last_at"] == minute(7), "the time of the file, if the record has none"
    send(says("Done too.", None), sid=COPY)
    assert before <= state(COPY)["last_at"] <= datetime.now(UTC)
    # A machine whose clock is a day fast: its session cannot stand ahead of now for a day.
    send(says("Ahead.", 60 * 24), sid=SID)
    assert state()["last_at"] <= datetime.now(UTC) and state()["answer"] == "Ahead."
    send(says("Still ahead.", 60 * 24 + 1), sid=SID)
    assert state()["answer"] == "Still ahead."
    # Python knows no time before the year 1: one such row would break the whole list.
    first = {"timestamp": "0001-01-01T00:00:00+23:59"}
    assert send(says("Long ago.") | first, sid=COPY[:-1] + "3").id is not None
    assert states().keys() == {(ACME, SID), (ACME, COPY)}


def test_a_failure_costs_the_state_and_not_the_piece(kb, monkeypatch, caplog):
    text = piece(typed("Go."), says("Done."))
    for nr, broken in enumerate(("read_piece", "_keep"), 1):
        with monkeypatch.context() as patched:
            patched.setattr(session_state, broken, failing)
            assert send(text + "\n" * nr) == ingest_queue.EnqueueResult(nr, requeued=False)
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        assert "Done" not in caplog.text
        caplog.clear()
    assert send("[" * 100_000 + "\n").id == 3, "JSON that is nested too deep to be read"
    assert (caplog.records, states(), queued()) == ([], {}, 3)


def test_without_its_table_a_piece_is_stored_as_ever(kb, caplog):
    with db.transaction() as conn:
        conn.execute("ALTER TABLE kb_test.session_states RENAME TO session_states_away")
    try:
        got = send(typed("Go."), says("Done."))
    finally:
        with db.transaction() as conn:
            conn.execute("ALTER TABLE kb_test.session_states_away RENAME TO session_states")
    assert got == ingest_queue.EnqueueResult(1, requeued=False)
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert queued() == 1


def test_a_locked_table_holds_no_piece_up(kb, monkeypatch, caplog):
    monkeypatch.setattr(session_state, "_LOCK_WAIT", "100ms")
    with db.transaction() as conn:
        conn.execute("LOCK TABLE kb_test.session_states IN ACCESS EXCLUSIVE MODE")
        with at_most(5):
            assert send(typed("Go."), says("Done.")).id is not None
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert (states(), queued()) == ({}, 1)


@pytest.mark.parametrize("fails", [False, True])
def test_what_follows_in_the_same_transaction_is_as_it_was(kb, monkeypatch, fails):
    if fails:
        monkeypatch.setattr(session_state, "_keep", failing)
    said = read_piece(piece(says("Done.")))
    with db.transaction() as conn:
        conn.execute("SELECT set_config('lock_timeout', '7s', true)")
        session_state.note(conn, ACME, {"source_uri": f"session:{SID}"}, said)
        assert conn.execute("SHOW lock_timeout").fetchone() == ("7s",)
    assert len(states()) == (0 if fails else 1)


@pytest.mark.parametrize(
    ("before", "many", "after"),
    [
        ("Go.", " ", "now"),
        ("", " ", "- now?"),
        ("Go.", "\n", "now?"),
        ("Go.", "\n \t", "# now?"),
        ("", "<ide_a>", ""),
        ("", "<ide_a></ide_a> ", "Go."),
        ("<task-notification>", "<result>", ""),
        ("<task-notification>", "<summary>", "<result></result>"),
        ("?", ")", "x"),
        ("", "`", ""),
        ("", "1) a?\n", ""),
        ("", "# ", ""),
    ],
)
def test_no_odd_text_holds_the_arrival_up(before, many, after):
    """The patterns run without a pause for the other requests, and the hook sends a piece again
    until it gets an answer: one that takes minutes would stop the server for everybody."""
    odd = before + many * 100_000 + after
    title = {"type": "custom-title", "customTitle": odd}
    dialog = calls("AskUserQuestion", questions=[{"question": odd}])
    text = piece(title, typed(odd), says(odd), dialog)
    with at_most(3):
        assert read_piece(text)


def test_a_large_piece_is_read_fast_and_before_a_connection_is_held(kb, monkeypatch):
    talk = [r for n in range(1400) for r in (calls("Bash", n), result(n), says("word " * 40, n))]
    text = piece(typed("Go."), *talk)[:950_000]
    text = text[: text.rindex("\n") + 1]
    assert len(text) > 900_000
    times = []
    for _ in range(3):
        started = time.perf_counter()
        assert read_piece(text).answer
        times.append(time.perf_counter() - started)
    assert min(times) < 0.2

    order = []
    read, connected = session_state.read_piece, queue_enqueue.transaction

    @contextmanager
    def watched():
        order.append("open")
        with connected() as conn:
            yield conn
        order.append("closed")

    monkeypatch.setattr(session_state, "read_piece", lambda t: order.append("read") or read(t))
    monkeypatch.setattr(queue_enqueue, "transaction", watched)
    send(text)
    assert order == ["open", "closed", "read", "open", "closed"] and state()["answer"]


# ---------------------------------------------- the neighbours, and switched off


@pytest.mark.parametrize(
    ("kind", "uri"),
    [
        ("memory", f"session:{SID}"),
        ("session", "doc:///srv/acme/README.md"),
        ("session", "/home/acme/.claude/projects/x.jsonl:0-900"),
        ("session", "session:"),
        ("session", None),
    ],
)
def test_only_a_piece_of_a_session_has_a_state(kb, kind, uri):
    text = piece(typed("Go."), says("Done."))
    assert ingest_queue.enqueue(ACME, text, kind=kind, source_uri=uri).id is not None
    assert states() == {}


def _arrivals(monkeypatch) -> tuple:
    """One of each thing that can happen to a piece, and all that is left of them."""
    with db.transaction() as conn:
        conn.execute(
            "TRUNCATE kb_test.ingest_queue, kb_test.ingest_resend_events, kb_test.session_states "
            "RESTART IDENTITY"
        )
    text = piece(typed(f"Go with {FAKE}."), says("Done. Shall I push it?"))
    raw = len(text.encode())
    stamp = FlushStamp(offset=0, bytes=raw, size=raw * 3, box="laptop-1", mtime=1_790_000_000)
    wrong = FlushStamp(offset=0, bytes=raw + 500, size=raw * 3)
    failed = piece(says("Failed once."))
    got = [
        send(text, flush=stamp, repo="acme/web", branch="main"),
        send(text, flush=stamp),  # sent again
        send(text, project="globex"),  # and under another project
        send(text, sid=COPY),  # and under another session
        send(text + "\n", flush=wrong),
        send(failed),
        ingest_queue.enqueue(ACME, text, kind="memory"),
    ]
    with db.transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET status = 'failed', attempts = 3 WHERE id = %s", (got[5].id,)
        )
    got += [send(failed), send(failed)]
    monkeypatch.setattr(settings, "kb_token", "kbtest-" + "0" * 32)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    from kbrest.server import build_app

    client = TestClient(build_app(), headers={"Authorization": f"Bearer {settings.kb_token}"})
    scope._reset_server_mode()
    body = {"project": ACME, "transcript": text + "\n\n", "session_uri": f"session:{SID}"}
    replies = [client.post("/api/ingest-session", json=body) for _ in range(2)]
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, project, kind, content, content_hash, chunk_key, status, attempts, "
            "requeue_count, error, meta FROM ingest_queue ORDER BY id"
        ).fetchall()
        ledger = conn.execute(
            "SELECT principal, uri, refused_rows, refused_bytes, last_kind, last_project, last_box "
            "FROM ingest_resend_events ORDER BY principal, uri"
        ).fetchall()
    return got, [(r.status_code, r.content) for r in replies], rows, ledger


def test_the_queue_is_the_same_with_the_feature_and_without(kb, monkeypatch):
    on = _arrivals(monkeypatch)
    assert state()["asks"], "the feature was on"
    monkeypatch.setattr(settings, "kb_status_days", 0)
    off = _arrivals(monkeypatch)
    assert off == on
    assert states() == {}
    got, replies, rows, ledger = on
    assert [g.id is None for g in got] == [
        False,
        True,
        True,
        True,
        False,
        False,
        False,
        False,
        True,
    ]
    assert got[7].requeued and got[7].id == got[5].id
    assert [r[0] for r in replies] == [202, 202]
    assert len(rows) == 5 and len(ledger) == 2 and FAKE not in str(rows)


def test_an_older_piece_that_arrives_beside_a_newer_one_changes_nothing(kb):
    """It waits until the newer one is stored, and is measured against that."""
    done = []
    with db.transaction() as conn:
        new = read_piece(piece(says("The newer words.", 10)))
        assert session_state.note(conn, ACME, {"source_uri": f"session:{SID}"}, new)
        older = threading.Thread(target=lambda: done.append(send(says("The older words.", 5))))
        older.start()
        older.join(0.5)
        assert not done, "it waits for the row"
    older.join(10)
    assert done[0].id is not None
    assert (state()["answer"], state()["last_at"]) == ("The newer words.", minute(10))


def test_a_refused_piece_changes_no_state(kb):
    text = piece(typed("Go."), says("Done."))
    send(text)
    kept = states()
    assert send(text).id is None
    assert send(text, sender=f"{ACME}@laptop-2").id is None
    assert send(text, project="globex").resend_of == 1
    assert send(text, sid=COPY).id is None
    assert states() == kept


def test_switched_off_nothing_is_read_or_kept(kb, monkeypatch, caplog):
    monkeypatch.setattr(settings, "kb_status_days", 0)
    monkeypatch.setattr(session_state, "read_piece", failing)
    assert send(typed("Go."), says("Done.")).id is not None
    assert states() == {} and not caplog.records
    with pytest.raises(InvalidOperation, match="KB_STATUS_DAYS is 0"):
        session_state.fill(3)


def test_the_setting_is_off_unless_it_is_a_number_above_zero(tmp_path):
    def days(line: str) -> int:
        path = tmp_path / "settings.env"
        path.write_text(line + "\n")
        return Settings(_env_file=path).kb_status_days

    assert Settings.model_fields["kb_status_days"].default == 0
    assert [days(line) for line in ("", "KB_STATUS_DAYS=", "KB_STATUS_DAYS=' '")] == [0, 0, 0]
    assert days("KB_STATUS_DAYS=3") == 3
    with pytest.raises(ValidationError):
        days("KB_STATUS_DAYS=three")


# -------------------------------------------------- the pieces of the last days


def test_fill_writes_the_rows_that_the_arrival_would_have_written(kb):
    talk = [typed("Go."), says("Shall I push it?")]
    send(*talk)
    send(says("I am ahead.", 60 * 24), sid=COPY[:-1] + "4", sender="owner")
    send(*[copied(r) for r in talk], typed("Yes.", 20), says("Pushed.", 21), sid=COPY)
    send(typed("Old."), says("An older piece.", 0.5))
    send(says("No time here.", None), sid=COPY[:-1] + "5")
    send(typed(NOTICE, 40), sid=COPY[:-1] + "6")
    arrived = states()
    assert len(arrived) == 4
    with db.transaction() as conn:
        conn.execute("TRUNCATE kb_test.session_states")
    assert session_state.fill(3) == 5
    assert states() == arrived
    assert session_state.fill(3) == 5
    assert states() == arrived


def test_fill_passes_over_a_piece_that_cannot_be_read_or_kept(kb, monkeypatch, caplog):
    read = session_state.read_piece
    monkeypatch.setattr(session_state, "read_piece", lambda t: failing() if "odd" in t else read(t))
    send(says("An odd one."), sid=COPY[:-1] + "3")
    send(
        {"forkedFrom": {"sessionId": "x\0" + SID}}, says("Pushed."), sid=COPY
    )  # no text for a table
    send(typed("Go."), says("Done."))
    caplog.clear()
    assert session_state.fill(3) == 1
    assert [r.levelname for r in caplog.records] == ["WARNING"] * 2
    assert "Pushed" not in caplog.text and list(states()) == [(ACME, SID)]


def test_fill_reads_only_the_last_days_and_only_for_the_owner(kb):
    send(typed("Go."), says("Done."))
    with db.transaction() as conn:
        conn.execute("UPDATE ingest_queue SET created_at = now() - interval '4 days'")
        conn.execute("TRUNCATE kb_test.session_states")
    assert session_state.fill(3) == 0 and states() == {}
    with machine(), pytest.raises(InvalidOperation, match="available to the KB owner only"):
        session_state.fill(9)
    assert session_state.fill(5) == 1 and state()["answer"] == "Done."
