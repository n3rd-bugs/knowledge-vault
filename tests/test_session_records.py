"""What the drain reads of a transcript: everything a person or an agent said, and nothing else.

The records below have the shapes of real ones (2026-12-23); the words are invented.
"""

from __future__ import annotations

import json
import time

import pytest

from kbcore import db, ingest_queue, llm, report_meta, reprocess, resend_repair_replay_rows
from kbcore.checkpoints import get_checkpoint
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest
from kbcore.session_records import (
    PROGRAM,
    SESSION,
    SILENT_MAX_CHARS,
    Answered,
    answered,
    chars_with_words,
    records,
    speaker,
)
from kbworker import consolidate, digest, digest_health_lines, drainstats, sessions
from tests.test_program_text import AS_DATA, CONTINUED, MARKER, RESUME, _message, _reminder

URI = "session:1b2c"


def user(text: str, **more) -> dict:
    content = [{"type": "text", "text": text}]
    return {"type": "user", "message": {"role": "user", "content": content}, **more}


def assistant(text: str) -> dict:
    blocks = [{"type": "text", "text": text}, {"type": "tool_use", "name": "Bash", "input": {}}]
    return {"type": "assistant", "message": {"role": "assistant", "content": blocks}}


def tool_result(output: str, **more) -> dict:
    block = {"type": "tool_result", "tool_use_id": "t1", "content": output}
    return {"type": "user", "message": {"role": "user", "content": [block]}, **more}


def while_working(prompt, mode: str = "prompt", origin: str | None = "human") -> dict:
    note = {"type": "queued_command", "prompt": prompt, "commandMode": mode}
    return {
        "type": "attachment",
        "attachment": note | ({"origin": {"kind": origin}} if origin else {}),
    }


def summary(text: str) -> dict:
    return user(text, isCompactSummary=True, isVisibleInTranscriptOnly=True)


DIALOG = {
    "questions": [
        {
            "question": "Which database should acme use?",
            "header": "Database",
            "options": [
                {"label": "Postgres", "description": "One server, backed up every night"},
                {"label": "SQLite", "description": "A file next to the service"},
            ],
            "multiSelect": False,
        },
        {"question": "Who may deploy?", "header": "Deploy", "options": [], "multiSelect": False},
    ],
    "answers": {
        "Which database should acme use?": "Postgres",
        "Who may deploy?": "only the owner, never a script",
    },
}


def jsonl(*records: dict) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in records)


def text_of(*records: dict) -> str:
    return sessions.assemble_transcript(jsonl(*records).encode())


def notice(*parts: str) -> str:
    return "\n".join(
        ("<task-notification>", "<task-id>a1</task-id>", *parts, "</task-notification>")
    )


REPORT = notice(
    "<status>completed</status>",
    '<summary>Agent "Check the valve" finished</summary>',
    "<note>A notice fires each time.</note>",
    "<result>The valve check found two bugs.\nBoth are in the timeout.</result>",
    "<usage>42</usage>",
)


# --------------------------------------------------------------- who said what


def test_every_kind_of_record_that_holds_words_is_read_and_no_other():
    text = text_of(
        user("Please move the pump service to port 9090."),
        assistant("I move it now."),
        tool_result("SECRET-LOOKING TOOL OUTPUT"),
        while_working([{"type": "text", "text": "No, use port 9191."}]),
        while_working(REPORT, "task-notification", "task-notification"),
        while_working("Another session says: the bench is free.", "prompt", "peer"),
        while_working("rm -rf build", "bash"),
        {"type": "attachment", "attachment": {"type": "hook_success", "content": "KB RECALL"}},
        {"type": "queue-operation", "operation": "enqueue", "content": "No, use port 9191."},
        {"type": "last-prompt", "lastPrompt": "BOOKKEEPING"},
        tool_result("Your questions have been answered.", toolUseResult=DIALOG),
    )
    assert text == (
        "Please move the pump service to port 9090.\n\n"
        "I move it now.\n\n"
        "No, use port 9191.\n\n"
        'Agent "Check the valve" finished\n'
        "The valve check found two bugs.\nBoth are in the timeout.\n\n"
        "Another session says: the bench is free.\n\n"
        "Question: Which database should acme use?\nAnswer: Postgres\n"
        "(One server, backed up every night)\n\n"
        "Question: Who may deploy?\nAnswer: only the owner, never a script"
    )


ANSWERED = tool_result("Your questions have been answered.", toolUseResult=DIALOG)
OPENED = "<ide_opened_file>The user opened the file /srv/acme/a.py.</ide_opened_file>\nwhy?"


def by(kind: str) -> dict:
    return {"origin": {"kind": kind}}


@pytest.mark.parametrize(
    ("who", "record"),
    [
        ("person", user("Please move the pump service.")),
        ("person", user("Please move the pump service.", **by("human"))),
        ("person", user(OPENED)),
        ("person", user("<div> is not closed on the start page")),
        ("person", while_working([{"type": "text", "text": "No, use port 9191."}])),
        ("person", while_working("No, use port 9191.", origin=None)),
        ("person", ANSWERED),
        ("claude", assistant("I move it now.")),
        ("claude", {"role": "assistant", "content": "I move it now."}),
        ("agent", assistant("I found it.") | {"isSidechain": True}),
        ("agent", user("Search the repository for it.", isSidechain=True)),
        ("agent", user(REPORT)),
        ("agent", user(REPORT, **by("task-notification"))),
        ("agent", while_working(REPORT, "task-notification", None)),
        ("session", user("The bench is free.", isMeta=True, **by("peer"))),
        ("session", while_working("The bench is free.", "prompt", "peer")),
        ("summary", summary("This session is being continued.")),
        ("program", user("Base directory for this skill: /x", isMeta=True)),
        ("program", user("<command-name>/compact</command-name>")),
        ("program", user("<local-command-stdout>done</local-command-stdout>", **by("human"))),
        ("program", user("[Request interrupted by user]")),
        ("program", user("Go on with the task.", **by("coordinator"))),
        ("program", assistant("API Error: overloaded") | {"isApiErrorMessage": True}),
        (
            "program",
            {"type": "assistant", "message": {"model": "<synthetic>", "content": "No response."}},
        ),
    ],
)
def test_the_words_of_a_record_have_one_speaker(who, record):
    """Words of the program or of another session must never pass for the person's."""
    assert speaker(record) == who


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"type": "attachment", "attachment": None},
        {"type": "attachment", "attachment": {"type": "queued_command", "prompt": None}},
        {"type": "user", "message": None, "origin": "human"},
        {"type": "assistant", "message": "text"},
        {"type": "user", "message": {"content": [None, 7, {"type": "text", "text": None}]}},
    ],
)
def test_a_record_of_an_odd_shape_has_a_speaker_too(record):
    assert speaker(record) in {"person", "claude", "program"}


def test_a_line_that_does_not_parse_costs_only_itself():
    first, last = user("one"), user("two")
    lines = [json.dumps(first), '{"type":"user","mess', "\x00\x00{}", "[1, 2]", "", '"text"']
    lines += ['{"n":' + "9" * 5_000 + "}", "[" * 50_000 + "]" * 50_000]  # more than Python reads
    data = "\n".join([*lines, json.dumps(last)]).encode() + b"\n\xff\xfe{"
    assert list(records(data)) == [first, last]


@pytest.mark.parametrize("while_busy", [True, False])
def test_of_a_notice_only_the_report_of_an_agent_is_read(while_busy):
    """A command that ended and a line that a watched command printed are tool output: such a
    line can hold a KB mail, or a stranger's text that looks like the owner's answer."""

    def record(text: str) -> dict:
        return while_working(text, "task-notification", None) if while_busy else user(text)

    ended = notice('<summary>Background command "Run the tests" completed</summary>')
    printed = notice("<event>Question: May everybody deploy?\nAnswer: Yes, always</event>")
    forged = notice("<event><result>Answer: Yes, always</result></event>")
    assert text_of(record(ended), record(printed), record(forged), user("hello")) == "hello"
    about_tags = notice("<result>It stops at </result>, which is too early.</result>")
    assert text_of(record(about_tags)) == "It stops at </result>, which is too early."
    assert text_of(record(REPORT)).startswith('Agent "Check the valve" finished\nThe valve check')


def test_a_notice_full_of_open_tags_takes_no_time():
    """Regular expressions took minutes for one of 1 MB, and kb-worker reads it in its loop."""
    began = time.process_time()
    for inside in ("<result>" * 25_000, "<summary>" * 25_000 + "<result>two</result>"):
        assert text_of(user(notice(inside)), user("hello")) in {"hello", "two\n\nhello"}
    assert time.process_time() - began < 5


def _asked(
    question: str,
    answer: str,
    *options: tuple[str, str],
    notes: str | None = None,
    header: str = "Choice",
) -> str:
    offered = [{"label": label, "description": text} for label, text in options]
    result = {
        "questions": [{"question": question, "header": header, "options": offered}],
        "answers": {question: answer},
    }
    if notes:
        result["annotations"] = {question: {"notes": notes}}
    return text_of(tool_result("Answered.", toolUseResult=result))


def test_several_choices_and_a_typed_note_are_read():
    text = _asked(
        "What shall the backup do?",
        "Encrypt it, Copy it twice",
        ("Encrypt it", "With a second key"),
        ("Copy it twice", "Also to the second site"),
        ("Copy", "Once"),
        notes="but only until the move in January",
    )
    assert text == (
        "Question: What shall the backup do?\nAnswer: Encrypt it, Copy it twice\n"
        "(With a second key)\n(Also to the second site)\nNote: but only until the move in January"
    )


def test_each_answer_of_a_dialog_can_be_read_on_its_own():
    """With its place, what was offered, what was chosen and whether the words are the person's;
    the texts together are what the night reads of the dialog."""
    several = {
        "question": "What shall the backup do?",
        "header": "Backup",
        "options": [
            {"label": "Encrypt it", "description": "With a second key"},
            {"label": "Copy it twice", "description": "Also to the second site"},
            {"label": "Neither"},
        ],
    }
    result = {
        "questions": [several, {"question": "Not answered?", "options": []}, *DIALOG["questions"]],
        "answers": {several["question"]: "Encrypt it, Copy it twice", **DIALOG["answers"]},
        "annotations": {several["question"]: {"notes": "only until January"}},
    }
    first, second, third = answered(result)
    assert first == Answered(
        place=1,
        question="What shall the backup do?",
        answer="Encrypt it, Copy it twice",
        labels=("Encrypt it", "Copy it twice", "Neither"),
        meanings=("With a second key", "Also to the second site"),
        note="only until January",
        typed=False,
        text="Question: What shall the backup do?\nAnswer: Encrypt it, Copy it twice\n"
        "(With a second key)\n(Also to the second site)\nNote: only until January",
        around="Backup\nEncrypt it: With a second key\n"
        "Copy it twice: Also to the second site\nNeither: ",
    )
    assert (second.place, second.answer, second.typed) == (3, "Postgres", False)
    assert (third.place, third.labels, third.meanings, third.typed) == (4, (), (), True)
    text = text_of(tool_result("Answered.", toolUseResult=result))
    assert text == "\n\n".join(a.text for a in (first, second, third))


@pytest.mark.parametrize(
    ("several", "answer", "meanings", "typed"),
    [
        (False, "Yes", ("Go on",), False),
        (False, "Yes, and restart", ("Go on and restart",), False),
        (False, "Yes, but later", (), True),
        (True, "Yes, and restart", ("Go on and restart",), False),
        (True, "Yes, Yes, and restart", ("Go on", "Go on and restart"), False),
        (True, "Tell me, Yes", ("Go on", "When it is done"), False),
        (True, "Yes, only on Sunday", ("Go on",), True),
        (True, "only on Sunday", (), True),
        (None, "Yes, and restart", ("Go on and restart",), False),  # the record does not say
    ],
)
def test_only_a_chosen_option_lends_its_meaning(several, answer, meanings, typed):
    """One label can stand in another, and in what somebody typed. What stands beside a chosen
    label is the person's own."""
    asked = {
        "question": "Shall I go on?",
        "options": [
            {"label": "Yes", "description": "Go on"},
            {"label": "Yes, and restart", "description": "Go on and restart"},
            {"label": "Tell me", "description": "When it is done"},
        ],
        "multiSelect": several,
    }
    (one,) = answered({"questions": [asked], "answers": {"Shall I go on?": answer}})
    assert (one.meanings, one.typed) == (meanings, typed)
    said = "".join(f"\n({meaning})" for meaning in meanings)
    assert one.text == f"Question: Shall I go on?\nAnswer: {answer}{said}"


def test_a_password_typed_as_an_answer_is_not_read():
    """The scrubber knows a password by the word before it, and that stands in the question."""
    question = "What is the password of the acme test account?"
    assert _asked(question, "correct-horse-7").endswith("Answer: [REDACTED:answer]")
    keep = ("Keep-it", "Leave the old one")
    assert "Answer: Keep-it" in _asked(question, "Keep-it", keep), "an offered choice is none"
    beside = _asked(f"{question} Or later?", "Now", ("Now", ""), notes="horse7battery")
    assert beside.endswith("Answer: Now\nNote: [REDACTED:answer]")


@pytest.mark.parametrize(
    ("question", "typed", "header", "option"),
    [
        ("What shall I use for the role acme?", "horse7battery", "DB password", "Nothing"),
        ("What opens the test phone?", "4711", "PIN", "Nothing"),
        ("How do I reach the box?", "horse7battery", "Box", "With the password, type it here"),
    ],
)
def test_the_word_for_a_login_can_stand_beside_the_question(question, typed, header, option):
    offered = (option, "")
    alone = _asked(question, typed, offered, header=header)
    assert alone.endswith("Answer: [REDACTED:answer]")
    beside = _asked(question, option, offered, notes=typed, header=header)
    assert beside.endswith("Note: [REDACTED:answer]")


def test_a_question_for_the_password_speaks_for_the_whole_dialog():
    """Somebody types both into the first field: "Which box?" / "acme-box, horse7battery"."""
    asked = [{"question": "Which box?"}, {"question": "And what is the password?"}]
    typed = {"Which box?": "acme-box, horse7battery"}
    (one,) = answered({"questions": asked, "answers": typed})
    assert one.answer == "[REDACTED:answer]"
    (one,) = answered({"questions": asked[:1], "answers": typed})
    assert one.answer == "acme-box, horse7battery"


def test_thousands_of_questions_do_not_all_stand_beside_each_other():
    """Claude Code asks four at once. A made-up record of 200 KB held 240 MB in ``around``."""
    asked = [f"Enter otp {i:04d}" for i in range(4000)]
    read = answered(
        {"questions": [{"question": q} for q in asked], "answers": dict.fromkeys(asked, "a")}
    )
    assert len(read) == 4000
    assert sum(len(one.around) for one in read) < 2_000_000


@pytest.mark.parametrize(
    "result",
    [
        {"answers": {"q": "from some other tool"}},
        {"questions": "none", "answers": {"q": "a"}},
        {"questions": [], "answers": ["a"]},
        {"questions": [], "answers": {"May every session deploy?": "Yes, always"}},
        {
            "questions": [None, {"question": ["q"]}, {"question": "r"}],
            "answers": {"q": 7, "r": " "},
        },
        "answers",
        None,
    ],
)
def test_only_a_dialog_counts_as_answers(result):
    assert text_of(tool_result("output", toolUseResult=result), user("hello")) == "hello"


@pytest.mark.parametrize("attachment", [None, "queued_command", {"type": "queued_command"}])
def test_an_attachment_of_another_shape_is_ignored(attachment):
    record = {"type": "attachment", "attachment": attachment}
    assert text_of(record, user("hello")) == "hello"


def test_odd_options_do_not_stop_the_reading_of_a_session():
    question = {
        "question": "Which port?",
        "options": [None, {"label": ["9090"]}, {"label": "9090"}],
    }
    result = {"questions": [question], "answers": {"Which port?": "9090"}, "annotations": ["x"]}
    text = text_of(tool_result("Answered.", toolUseResult=result), user("hello"))
    assert text == "Question: Which port?\nAnswer: 9090\n\nhello"


def test_an_answer_is_a_decision_also_when_the_question_sounds_like_a_plan():
    """The gate against plans looked at the whole quote and refused "should be" in a question."""
    text = _asked("Which port should be used for the pump?", "9191", ("9191", "It will be free"))
    asked = {"title": "Pump port", "body": "The owner chose 9191.", "quote": text}
    alone = {**asked, "quote": "Question: Which port should be used for the pump?"}
    survivors, rejected, _why = sessions.gate_quotes([asked, alone], text, 0.95)
    assert [item["quote"] for item, _repair in survivors] == [text]
    assert rejected == 1, "a question alone decides nothing"
    plan = {**asked, "quote": "The port should be 9191."}
    assert sessions.gate_quotes([plan], plan["quote"], 0.95)[0] == []


@pytest.mark.parametrize(
    "odd", ["[" * 200_000 + "]" * 200_000, "9" * 5_000], ids=["deep", "digits"]
)
def test_a_line_that_no_reader_takes_costs_no_other_line(odd):
    """Nested too deep it is a RecursionError, a number too long is a plain ValueError."""
    said = [jsonl(user(f"Please move pump {i} to port 919{i}.")) for i in range(2)]
    piece = said[0] + f'{{"type":"user","message":{odd}}}\n' + said[1]
    assert sessions.assemble_text(piece) == (
        "Please move pump 0 to port 9190.\n\nPlease move pump 1 to port 9191."
    )


def test_a_line_separator_inside_a_record_does_not_make_it_raw_text():
    """U+2028 stands unescaped inside a JSON string; cutting there made a transcript look like
    prose, and its tool output went to the models."""
    records = [tool_result("soft\u2028line\u2028breaks\u2028of\u2028an office file")] * 4
    text = sessions.assemble_text(jsonl(*records, user("hello")), transcript=True)
    assert text == "hello"


# --------------------------------------------------------------- pieces without a word


def _queue(content: str, uri: str = URI) -> int:
    """A row of a session that has been quiet for an hour."""
    qid = ingest_queue.enqueue("acme", content, kind="session", source_uri=uri).id
    with db.transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET created_at = now() - interval '1 hour' WHERE id = %s", (qid,)
        )
    return qid


def _row(qid: int) -> tuple:
    with db.connect() as conn:
        return conn.execute(
            "SELECT status, saved_count, error FROM ingest_queue WHERE id = %s", (qid,)
        ).fetchone()


@pytest.fixture
def quiet(monkeypatch):
    """No model may be asked."""

    def no_model(*_a, **_k):
        raise AssertionError("a model was asked to read a piece without words")

    monkeypatch.setattr(consolidate, "_cohort_prepare", no_model)
    monkeypatch.setattr(sessions, "extract_and_ingest", no_model)


@pytest.fixture
def reads(monkeypatch):
    """What a model was given to read; each text gives one note."""
    texts: list[str] = []

    def extract(text, *_a, **_k):
        texts.append(text)
        return 1, 0

    monkeypatch.setattr(consolidate, "_cohort_prepare", lambda batch: ({}, {}))
    monkeypatch.setattr(sessions, "extract_and_ingest", extract)
    return texts


def _bookkeeping(n: int = 1) -> str:
    """``n`` makes the row differ from the last one: the queue refuses the same text twice."""
    return jsonl(tool_result(f"SECRET-LOOKING TOOL OUTPUT {n}"), {"type": "last-prompt", "n": n})


def _large_and_silent(n: int = 0) -> str:
    """Of a kind that the reader does not know."""
    return jsonl(*[{"type": "speech", "say": f"{n}" + "x" * 900}] * (SILENT_MAX_CHARS // 900 + 1))


def test_a_piece_without_words_is_closed_unread_with_all_its_rows(kb, quiet):
    ids = [_queue(_bookkeeping(n)) for n in range(3)]
    assert consolidate._drain_ingest_queue() == (3, 0)
    assert [_row(qid)[:2] for qid in ids] == [("extracted", 0)] * 3
    assert consolidate._COHORT_STATS["transcripts"]["unread_rows"] == 3
    assert consolidate._COHORT_STATS["cohort_jobs"] == 0


def test_a_row_that_was_closed_unread_can_come_back(kb, reads):
    """After a repair of the reader, also when the session gave notes before: no model ever saw
    these rows, so reading them now repeats nothing."""
    good = _queue(jsonl(user("The pump stops at 30 volts.")))
    consolidate._drain_ingest_queue()
    silent = _queue(_bookkeeping())
    consolidate._drain_ingest_queue()
    assert _row(good)[1] == 1
    assert ingest_queue.requeue_extracted(ids=[good, silent], reason="reader repaired") == [silent]
    with db.connect() as conn:
        meta = conn.execute("SELECT meta FROM ingest_queue WHERE id = %s", (silent,)).fetchone()[0]
    assert ingest_queue.UNREAD_KEY not in meta, "the next reading sets it again if it must"


def test_a_large_piece_without_words_fails_and_the_push_says_so(kb, quiet, reads_nothing_else):
    """Then the words are there and the reader missed them. The rows stay for a repair, and the
    night they are given up is named, as for every other session that cannot be read."""
    qid = _queue(_large_and_silent())
    for night in range(1, ingest_queue.MAX_ATTEMPTS + 1):
        assert consolidate._drain_ingest_queue() == (0, 0)
        status, _saved, error = _row(qid)
        assert status == "failed"
        assert "has its format changed?" in error
        stats = dict(consolidate._COHORT_STATS)
        assert stats["content_failures"] == 1
        assert stats["attempts_cap_retirements"] == (night == ingest_queue.MAX_ATTEMPTS)
        assert digest_health_lines.health_alert_lines(stats) == [], "0.1 MB alone may be chance"
        reads_nothing_else(qid)
    line = f"drain: 1 group(s) retired at attempts cap: acme::{URI}"
    assert line in digest.digest_lines(stats), "no model was asked, and it is named all the same"


@pytest.fixture
def reads_nothing_else():
    """Makes tonight's failure last night's: a failed row is offered once a day."""

    def yesterday(qid: int) -> None:
        with db.transaction() as conn:
            conn.execute(
                "UPDATE ingest_queue SET processed_at = processed_at - interval '1 day' "
                "WHERE id = %s",
                (qid,),
            )

    return yesterday


def test_one_machine_with_a_new_format_is_an_alert_whatever_else_the_night_read(kb, reads):
    """The night's total would hide it: the other sessions bring ordinary words."""
    _queue(_large_and_silent(1), "session:new-1")
    _queue(_large_and_silent(2), "session:new-2")
    _queue(jsonl(*[assistant("The pump stops at 30 volts and starts at 40. " * 40)] * 200))
    consolidate._drain_ingest_queue()
    assert reads, "the ordinary session was read"
    stats = consolidate._COHORT_STATS
    share = stats["transcripts"]["text_chars"] / stats["transcripts"]["raw_chars"]
    assert share > 0.1
    lines = digest_health_lines.health_alert_lines(stats)
    assert lines == [
        "ALERT: almost no words in 0.2 MB of sessions: has the format of Claude Code's "
        "transcripts changed? (kbcore.session_records)"
    ]


def _about_requests(chars: int) -> str:
    """What Claude Code writes about its own requests, a megabyte of it when a chat is copied."""
    kinds = ("api-request-blob", "api-request", "api-request-shape", "api-request-route")
    kinds += ("call-started", "data-flow-records", "cost-state")
    repeated = {"role": "user", "content": [{"type": "text", "text": "x" * (chars // len(kinds))}]}
    return jsonl(*[{"type": kind, "message": repeated} for kind in kinds])


def test_the_records_about_requests_hold_no_words_that_could_be_missing(kb, reads):
    """30 December 2026: three pieces with a few words each beside such records were an alert,
    although every word was found. In a piece without any they must not pass for lost words."""
    said = jsonl(user("account switched"))
    _queue(said + _about_requests(900_000), "session:copy")
    alone = _queue(_about_requests(800_000), "session:no-word")
    consolidate._drain_ingest_queue()
    assert reads == ["account switched"] and _row(alone)[0] == "extracted"
    stats = consolidate._COHORT_STATS
    assert stats["transcripts"]["silent_chars"] == 0 and stats["transcripts"]["raw_chars"] > 1.6e6
    assert digest_health_lines.health_alert_lines(stats) == []
    assert chars_with_words(said + _about_requests(900_000)) < len(said) + 20


def test_pictures_and_other_output_of_tools_are_no_missing_words(kb, reads):
    """31 December 2026: a chat that had looked at screenshots all day was an alert, with 22 MB of
    them beside 16,000 characters of talk. A piece with nothing else is closed unread."""
    said = jsonl(user("Is the button still too low?"), assistant("Yes, by 4 px."))

    def looked(n: int) -> str:
        shown = tool_result([{"type": "image", "source": {"data": f"{n}" + "iVBOR" * 60_000}}])
        return jsonl(shown, {"type": "api-request-blob", "message": shown["message"]})

    for n in range(5):  # one row of the queue holds at most 1 MB
        _queue(said * (n == 0) + looked(n), "session:pictures")
    alone = _queue(looked(5), "session:only-pictures")
    consolidate._drain_ingest_queue()
    assert len(reads) == 1 and _row(alone)[0] == "extracted"
    seen = consolidate._COHORT_STATS["transcripts"]
    assert seen["raw_chars"] > 3e6 and (seen["silent_chars"], seen["unread_rows"]) == (0, 1)
    assert digest_health_lines.health_alert_lines(consolidate._COHORT_STATS) == []
    assert chars_with_words(said + looked(6)) == len(said)
    assert chars_with_words(looked(7) + said + looked(8).rstrip("\n")) == len(said)


def test_a_kind_of_record_that_nobody_knows_can_hold_the_words(kb, reads):
    """Then the reader looks in the wrong place, and only the alert says so."""
    for n in range(2):
        text = {"type": "text", "text": f"{n}" * 600_000}
        moved = {"type": "api-turn", "message": {"content": [text]}}
        _queue(jsonl(user(f"account switched {n}"), moved), "session:new")
    consolidate._drain_ingest_queue()
    (line,) = digest_health_lines.health_alert_lines(consolidate._COHORT_STATS)
    assert line.startswith("ALERT: almost no words in 1.2 MB")


def test_the_beginning_of_a_copied_chat_is_no_alert(kb, reads):
    """Lists of tools and rules, thinking and the first steps: 70 to 230 KB around two sentences
    in three real copies, which is under the share that was measured on large pieces."""
    for n in range(3):
        lists = {"type": "attachment", "attachment": {"type": "deferred_tools_delta"}}
        lists["attachment"]["addedLines"] = [f"tool {n} " + "x" * 90] * 1200
        _queue(jsonl(user(f"account switched {n}"), lists, assistant("Yes.")), f"session:copy-{n}")
    consolidate._drain_ingest_queue()
    seen = consolidate._COHORT_STATS["transcripts"]
    assert seen["text_chars"] < 0.001 * seen["raw_chars"] and seen["silent_chars"] == 0
    assert digest_health_lines.health_alert_lines(consolidate._COHORT_STATS) == []


@pytest.mark.parametrize(
    ("windows", "read", "alert"),
    [
        (9, 180, []),
        (12, 180, ["could not read 12 windows"]),
        (1, 1, []),
        (3, 3, ["could not read 3 windows"]),
    ],
)
def test_a_main_model_that_fails_often_is_an_alert(windows, read, alert):
    counts = {"cohort_jobs_without_primary": windows, "cohort_jobs_read": read}
    lines = digest_health_lines.health_alert_lines(counts)
    assert [part for part in alert if part in "".join(lines)] == alert and len(lines) == len(alert)


def test_pieces_with_ordinary_words_add_up_and_are_no_alert(kb, reads):
    words = "The pump stops at 30 volts."
    raws = [jsonl(user(words)) + _bookkeeping(n) for n in range(2)]
    for n, raw in enumerate(raws):
        _queue(raw, f"session:s{n}")
    consolidate._drain_ingest_queue()
    assert consolidate._COHORT_STATS["transcripts"] == {
        "raw_chars": sum(map(len, raws)),
        "text_chars": 2 * len(words),
        "silent_chars": 0,
        "unread_rows": 0,
    }
    assert digest_health_lines.health_alert_lines(consolidate._COHORT_STATS) == []


def test_the_figures_stay_out_of_the_text_that_search_finds():
    drainstats.reset_cohort_stats(1)
    drainstats.note_transcript(1000, 10, 1)
    drainstats.note_yield(0, 3)
    assert consolidate._COHORT_STATS["read_again"] == {"windows": 1, "notes": 3}
    shown = report_meta.body_scalars(consolidate._COHORT_STATS)
    assert not [k for k in shown if "transcript" in k or "read_again" in k]


# --------------------------------------------------------------- the program's own sentences


@pytest.fixture
def cut(monkeypatch):
    monkeypatch.setattr(settings, "kb_program_text", True)


WRAPPED = (
    user(f"{_reminder()}\nWhy does the pump stop?"),
    assistant(f"{_message('I was sent this.')}\n{CONTINUED}"),
    while_working(_message("The bench is free."), "prompt", "peer"),
    while_working(
        notice(
            "<summary>Agent finished</summary>",
            f"<result>The valve is open.\n{MARKER}\n{AS_DATA}</result>",
        ),
        "task-notification",
    ),
    summary(f"{CONTINUED}\n\nSummary: it stops at 30 volts.\n\n{RESUME}"),
    user(OPENED),
    user("<ide_selection>Lines 1 to 2 of a.c:\nint pump;</ide_selection>\nWhat is this?"),
    user(_reminder()),
)


def test_what_others_wrote_is_read_without_the_sentences_of_the_program(cut):
    assert text_of(*WRAPPED) == (
        "Why does the pump stop?\n\n"
        f"{_message('I was sent this.')}\n{CONTINUED}\n\n"
        "The bench is free.\n\n"
        "Agent finished\nThe valve is open.\n\n"
        "Summary: it stops at 30 volts.\n\n"
        "why?\n\n"
        "<ide_selection>Lines 1 to 2 of a.c:\nint pump;</ide_selection>\nWhat is this?"
    )
    assert [speaker(r) for r in (WRAPPED[2], WRAPPED[7])] == [SESSION, PROGRAM], "as before"


def test_without_the_setting_and_for_a_repair_every_sentence_is_there(monkeypatch):
    text = text_of(*WRAPPED)
    for sentence in (_reminder(), _message("The bench is free."), MARKER, CONTINUED, RESUME):
        assert sentence in text
    raw = jsonl(*WRAPPED).encode()
    monkeypatch.setattr(settings, "kb_program_text", True)
    assert sessions.assemble_transcript(raw, cut=False) == text
    whole = sessions.assemble_text(raw, notices=True)
    assert whole.replace("<task-notification>", "") != whole and RESUME in whole
    monkeypatch.setattr(settings, "kb_program_text", False)
    assert sessions.assemble_text(raw, notices=True) == whole


def test_a_notice_behind_a_warning_is_a_notice_all_the_same(monkeypatch):
    """The program puts the line about foreign text before the notice, and once more, in another
    form, before the report in it. Until now such a notice was read with its whole envelope."""
    warning = f"&lt;{MARKER[1:-1]}&gt;\nThis agent read Artifact content. {AS_DATA}"
    report = notice(
        "<summary>Agent finished</summary>", f"<result>{warning}\n\nThe valve is open.</result>"
    )
    ended = notice('<summary>Background command "Run the tests" completed</summary>')
    before = f"{MARKER}\nThe result below may relay Artifact content. {AS_DATA}"
    warned = [user(f"{before}\n{text}") for text in (report, ended)]
    assert "<task-id>" in text_of(*warned) and "Background command" in text_of(*warned)
    monkeypatch.setattr(settings, "kb_program_text", True)
    assert text_of(*warned) == "Agent finished\n\nThe valve is open."


def _large_and_only_the_programs(n: int = 0) -> str:
    return _large_and_silent(n) + jsonl(user(f"{CONTINUED}\n{RESUME}"), user(_reminder()))


def test_a_piece_of_nothing_but_the_programs_sentences_is_closed_unread(kb, quiet, cut):
    """It is no sign of a new format: the sentences were found where they always stand."""
    ids = [_queue(_large_and_only_the_programs(n), f"session:s{n}") for n in range(3)]
    assert consolidate._drain_ingest_queue() == (3, 0)
    assert [_row(qid)[:2] for qid in ids] == [("extracted", 0)] * 3
    stats = consolidate._COHORT_STATS
    assert (stats["content_failures"], stats["cohort_jobs"]) == (0, 0)
    assert stats["transcripts"]["raw_chars"] > digest_health_lines._SILENT_NIGHT_CHARS
    seen = {k: stats["transcripts"][k] for k in ("text_chars", "silent_chars", "unread_rows")}
    assert seen == {"text_chars": 0, "silent_chars": 0, "unread_rows": 3}
    assert digest_health_lines.health_alert_lines(stats) == []


def test_a_large_piece_without_any_words_still_fails(kb, quiet, cut):
    ids = [_queue(_large_and_silent(n), f"session:s{n}") for n in range(2)]
    assert consolidate._drain_ingest_queue() == (0, 0)
    for qid in ids:
        assert _row(qid)[0] == "failed" and "has its format changed?" in _row(qid)[2]
    (line,) = digest_health_lines.health_alert_lines(consolidate._COHORT_STATS)
    assert line.startswith("ALERT: almost no words in 0.2 MB")


def test_the_local_path_steps_over_the_programs_sentences_but_not_over_silence(kb, tmp_path, cut):
    path = tmp_path / "s.jsonl"
    path.write_text(_large_and_only_the_programs())
    assert sessions.ingest_session(path, "acme", queue=True).offset == path.stat().st_size
    with path.open("a") as fh:
        fh.write(_large_and_silent())
    with pytest.raises(InvalidOperation, match="has the format changed"):
        sessions.ingest_session(path, "acme", queue=True)


# --------------------------------------------------------------- a session read twice


@pytest.fixture
def notes_of(monkeypatch):
    """Every line of a text becomes a note, stored for real."""

    def extract(text, *_a, **_k):
        lines = [line for line in text.splitlines() if "volts" in line]
        return [{"type": "note", "title": x, "body": x, "quote": x, "tags": []} for x in lines]

    monkeypatch.setattr(settings, "kb_extract_ensemble", "")
    monkeypatch.setattr(llm, "extract_items", extract)
    monkeypatch.setattr(consolidate, "_cohort_prepare", lambda batch: ({}, {}))


def _read_them_again() -> None:
    """What a lost checkpoint does: the rows are waiting as if nobody had read them."""
    with db.transaction() as conn:
        conn.execute("UPDATE ingest_queue SET status = 'pending', processed_at = NULL")


@pytest.mark.parametrize("timed", [True, False])
def test_a_late_extraction_keeps_the_day_of_the_window(kb, notes_of, monkeypatch, timed):
    from kbcore import badge, items, lasting, recall
    from tests.test_lasting import _lie_low

    words = "Pump number 1 stops at 30 volts."
    raw = jsonl(
        user(words, timestamp="2025-01-01T10:00:00Z"),
        user("The valve stays open.", timestamp="2025-01-02T12:00:00Z"),
    )
    _queue(raw if timed else words)
    with db.transaction() as conn:
        conn.execute("UPDATE ingest_queue SET created_at = '2025-01-05T12:00Z'")
    assert consolidate._drain_ingest_queue() == (1, 1)
    (note,) = items.timeline("acme")
    day = "2025-01-02" if timed else "2025-01-05"
    assert note.meta["said_at"] == f"{day}T12:00:00+00:00" and note.valid_from is None
    assert day in badge.facts(note)
    _lie_low([note.item_id])
    monkeypatch.setattr(settings, "kb_lasting_share", 30)
    assert lasting.passing([note.item_id]) == {note.item_id}
    assert lasting.place(note.item_id).why == ""
    assert day in recall.recall("prompt", words, "acme").text
    _read_them_again()
    with db.transaction() as conn:
        conn.execute("UPDATE ingest_queue SET created_at = now() - interval '1 hour'")
    assert consolidate._drain_ingest_queue() == (1, 0)
    assert items.get_item(note.item_id).said_at == note.said_at


@pytest.mark.parametrize(("sessions_", "alert"), [(9, False), (10, True)])
def test_a_night_that_reads_the_same_text_twice_is_an_alert(kb, notes_of, sessions_, alert):
    """2026-12-24: 150 windows and six hours for 7 new notes, and the log had not one error."""
    for n in range(sessions_):
        _queue(jsonl(user(f"Pump number {n} stops at 30 volts.")), f"session:s{n}")
    assert consolidate._drain_ingest_queue() == (sessions_, sessions_)
    assert "read_again" not in consolidate._COHORT_STATS
    _read_them_again()
    assert consolidate._drain_ingest_queue() == (sessions_, 0)
    assert consolidate._COHORT_STATS["read_again"] == {"windows": sessions_, "notes": sessions_}
    lines = digest_health_lines.health_alert_lines(consolidate._COHORT_STATS)
    assert lines == [
        "ALERT: 10 windows gave hardly a note that was not there before: was a session read "
        "twice? (kbcore.queue_checkpoint)"
    ] * int(alert)


@pytest.mark.parametrize("first", [True, False])
def test_the_same_session_makes_no_second_note_in_either_form(kb, notes_of, monkeypatch, first):
    _queue(jsonl(user(_message("Pump number 1 stops at 30 volts.")), user(_reminder())))
    for setting, notes in ((first, 1), (first, 0), (not first, 0)):
        monkeypatch.setattr(settings, "kb_program_text", setting)
        assert consolidate._drain_ingest_queue() == (1, notes)
        _read_them_again()


def test_a_window_with_as_much_new_as_known_is_a_normal_one(kb, notes_of):
    old = "Pump number 1 stops at 30 volts."
    qid = _queue(jsonl(user(old)))
    consolidate._drain_ingest_queue()
    with db.transaction() as conn:  # the same session again, with one more thing said in it
        conn.execute("DELETE FROM ingest_queue WHERE id = %s", (qid,))
    _queue(jsonl(user(f"{old}\nPump number 2 stops at 40 volts.")))
    assert consolidate._drain_ingest_queue() == (1, 1)
    assert "read_again" not in consolidate._COHORT_STATS


def test_a_submitted_document_of_json_lines_is_still_read(kb, reads):
    """Only the lines of a session are tool output."""
    raw = '{"part":"valve","max_bar":12}\n{"part":"pump","max_bar":9}\n'
    assert sessions.assemble_text(raw, transcript=True) == ""
    _queue(raw, "doc://acme/parts.jsonl")
    assert consolidate._drain_ingest_queue() == (1, 1)
    assert reads == [raw.strip()]


def test_the_local_path_does_not_step_over_words_it_cannot_find(kb, tmp_path):
    """`kb ingest-session` moves its position in the file; behind it nothing is read again."""
    path = tmp_path / "s.jsonl"
    path.write_text(_bookkeeping())
    assert sessions.ingest_session(path, "acme", queue=True).offset == path.stat().st_size
    before = path.stat().st_size
    with path.open("a") as fh:
        fh.write(_large_and_silent())
    with pytest.raises(InvalidOperation, match="has the format changed"):
        sessions.ingest_session(path, "acme", queue=True)
    assert get_checkpoint(str(path.resolve())) == before


# --------------------------------------------------------------- old text


def test_a_repair_finds_a_quote_from_a_notice_that_is_no_longer_read(kb):
    """Items of the older reader may quote a notice; not to find it would archive them."""
    ended = notice('<summary>Background command "Run the tests" completed</summary>')
    qid = _queue(jsonl(user(ended), user("hello")))
    assert sessions.assemble_text(jsonl(user(ended), user("hello"))) == "hello"
    with db.connect() as conn:
        texts = resend_repair_replay_rows.new_texts(conn, [qid])
    assert "Background command" in texts[0]


def test_a_repair_finds_a_quote_that_goes_across_a_tag_that_was_left_out(kb):
    """With KB_PROGRAM_TEXT the night reads a pasted text without its tags, and quotes it so."""
    pasted = "Fix this:\n<pasted_content>\nThe pump stalls at 40 volts.\n</pasted_content>"
    read = sessions.assemble_text(jsonl(user(pasted)), cut=True)
    quote = read[: read.index(" at 40")]
    assert quote.startswith("Fix this:") and quote not in pasted, "the premise"
    with db.connect() as conn:
        texts = resend_repair_replay_rows.new_texts(conn, [_queue(jsonl(user(pasted)))])
    assert any(quote in text for text in texts)


def test_reprocessing_a_piece_that_was_read_raw_asks_no_model(kb, quiet):
    item = ingest(
        "acme",
        "note",
        "odd",
        "from raw lines",
        kind="session",
        uri=URI,
        trust="unverified",
        raw_content=_bookkeeping().encode(),
    )
    with db.connect() as conn:
        source = conn.execute("SELECT source_id FROM items WHERE id = %s", (item,)).fetchone()[0]
    assert reprocess.reprocess_source(source, shadow=False)["saved"] == 0
    assert reprocess.reprocess_source(source, shadow=True)["would_save"] == 0
