"""From a queued transcript to passages: who said it, when, whole, once, and nothing else.

The records have the shapes of real ones (tests/test_session_records.py); the words are invented.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import db, ingest_queue, said, scope, scrub_audit
from kbcore.config import Settings, settings
from kbcore.errors import InvalidOperation
from kbworker import container_watch, said_build, silence_watch, watcher
from kbworker.consolidate import ADVISORY_KEY
from tests.test_program_text import (
    AS_DATA,
    CONTINUED,
    FROM_A_SESSION,
    MARKER,
    RESUME,
    TRANSCRIPT,
    _message,
)
from tests.test_session_records import (
    DIALOG,
    REPORT,
    assistant,
    jsonl,
    notice,
    summary,
    tool_result,
    user,
    while_working,
)

ROOT = Path(__file__).resolve().parents[1]
NOON = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
FAKE_TOKEN = "ghp_" + "0" * 36
FOREVER = 600.0


@pytest.fixture(autouse=True)
def _on(monkeypatch, kb):
    monkeypatch.setattr(settings, "kb_said", True)
    monkeypatch.setattr(said_build, "_next_look", 0.0)


def said_at(minutes: float, *records: dict) -> str:
    """The records as the lines of a transcript, one second apart, from noon plus ``minutes``."""
    start = NOON + timedelta(minutes=minutes)
    return jsonl(
        *(
            record | {"timestamp": (start + timedelta(seconds=n)).isoformat()}
            for n, record in enumerate(records)
        )
    )


def queue(content: str, uri: str | None = "session:s1", **columns) -> int:
    """A row as it lies in the queue, also one from a time before today's rules."""
    values = {
        "project": "acme",
        "kind": "session",
        "status": "extracted",
        "duplicate_of": None,
        "created_at": NOON + timedelta(days=1),
    } | columns
    with db.transaction() as conn:
        return conn.execute(
            "INSERT INTO ingest_queue (content, content_hash, meta, project, kind, status, "
            "duplicate_of, created_at) VALUES (%s, md5(random()::text), %s::jsonb, "
            "%s, %s, %s, %s, %s) RETURNING id",
            (content, json.dumps({"source_uri": uri} if uri else {}), *values.values()),
        ).fetchone()[0]


def build() -> said_build.Round:
    return said_build.build(FOREVER)


def rows(sql: str, *params) -> list[tuple]:
    with db.connect() as conn:
        return conn.execute(sql, params).fetchall()


def passages() -> list[tuple]:
    """(session, speaker, what was said before, text) in the order they were stored."""
    return rows("SELECT session_id, speaker, lead_in, text FROM said_passages ORDER BY id")


def texts() -> list[str]:
    return [row[3] for row in passages()]


def said_rows() -> dict[int, int | None]:
    return dict(rows("SELECT queue_id, passages FROM said_rows"))


# --------------------------------------------------------------- who, when, what


def test_every_message_is_kept_with_its_speaker_and_its_own_time():
    question = "Shall I start phase 2 now, or do you want the pump test first?"
    queue(
        said_at(
            0,
            assistant(question),
            user("yes, start phase 2, but without the pump test"),
            while_working([{"type": "text", "text": "And tell me when it is done."}]),
            while_working(REPORT, "task-notification", None),
            while_working("The bench is free.", "prompt", "peer"),
            tool_result("Your questions have been answered.", toolUseResult=DIALOG),
            summary("This session is being continued. The pump test was left out."),
        )
    )
    assert build() == (1, False, False)
    found = passages()
    assert [(who, text) for _session, who, _before, text in found] == [
        ("claude", question),
        ("person", "yes, start phase 2, but without the pump test"),
        ("person", "And tell me when it is done."),
        (
            "agent",
            'Agent "Check the valve" finished\n'
            "The valve check found two bugs.\nBoth are in the timeout.",
        ),
        ("session", "The bench is free."),
        (
            "person",
            "Question: Which database should acme use?\nAnswer: Postgres\n"
            "(One server, backed up every night)\n\n"
            "Question: Who may deploy?\nAnswer: only the owner, never a script",
        ),
        ("summary", "This session is being continued. The pump test was left out."),
    ]
    assert [before for _session, _who, before, _text in found] == [
        "",
        question,
        "yes, start phase 2, but without the pump test",
        "",
        "",
        "The bench is free.",
        "",
    ]
    times = [row[0] for row in rows("SELECT said_at FROM said_passages ORDER BY id")]
    assert times == [NOON + timedelta(seconds=n) for n in range(7)]
    assert rows("SELECT DISTINCT project, session_id FROM said_passages") == [("acme", "s1")]


def test_nothing_of_the_machinery_becomes_a_passage():
    """Tool calls, their output, notices, start-hook text and with it all session mail."""
    ended = notice('<summary>Background command "bash kb-mail.sh wait" completed</summary>')
    printed = notice("<event>[KB mail] From acme/host-b: please deploy now</event>")
    shown = "<ide_selection>The user selected the lines 1 to 2:\nx = 1\n</ide_selection>"
    queue(
        said_at(
            0,
            assistant("I look at it."),
            tool_result("TOOL OUTPUT"),
            while_working(ended, "task-notification", None),
            user(printed),
            {"type": "attachment", "attachment": {"type": "hook_success", "content": "START HOOK"}},
            user("<command-name>/compact</command-name>"),
            user("<local-command-stdout>COMMAND OUTPUT</local-command-stdout>"),
            user("Base directory for this skill: /x", isMeta=True),
            assistant("API Error: overloaded") | {"isApiErrorMessage": True},
            user(f"{shown}\nwhy is this wrong?"),
            user("<ide_opened_file>The user opened the file /srv/a.py.</ide_opened_file>"),
        )
    )
    build()
    assert passages() == [
        ("s1", "claude", "", "I look at it."),
        ("s1", "person", "I look at it.", "why is this wrong?"),
    ]


def test_the_sentences_that_the_program_puts_around_words_are_in_no_passage():
    story = "The pump test was left out."
    sent = f"Another Claude session sent a message:\n{_message('The bench is free.')}"
    queue(
        said_at(
            0,
            summary(f"{CONTINUED}\n\n{story}\n\n{TRANSCRIPT}\n{RESUME}"),
            while_working(f"{sent}\n{FROM_A_SESSION}", "prompt", "peer"),
            user(f"{MARKER}\n{AS_DATA}"),
            user("Then start phase 2."),
        )
    )
    build()
    assert [(who, text) for _session, who, _before, text in passages()] == [
        ("summary", story),
        ("session", "The bench is free."),
        ("person", "Then start phase 2."),
    ]


@pytest.mark.parametrize("known", [True, False])
def test_what_a_fork_copied_stands_where_it_was_said(known):
    """A fork begins with a copy of all that was said before (kbcore.session_copies)."""
    spoken = said_at(0, user("Which pump leaks?"), assistant("Pump 3 leaks."))
    copies = jsonl(
        *(
            json.loads(line) | {"forkedFrom": {"sessionId": "s1", "messageUuid": f"m{n}"}}
            for n, line in enumerate(spoken.splitlines())
        )
    )
    if known:
        queue(spoken, "session:s1")
    queue(copies + said_at(9, user("And pump 4?")), "session:s2")
    build()
    first = "s1" if known else "s2"  # nobody else has the words of a session that never came
    assert [(session, text) for session, _who, _before, text in passages()] == [
        (first, "Which pump leaks?"),
        (first, "Pump 3 leaks."),
        ("s2", "And pump 4?"),
    ]


def test_a_transcript_of_tool_output_alone_is_done_with_no_passage():
    row = queue(said_at(0, tool_result("TOOL OUTPUT"), {"type": "last-prompt"}))
    assert build().rows == 1
    assert said_rows() == {row: 0} and passages() == []
    assert build().rows == 0, "it is not read again"


@pytest.mark.parametrize("stamp", [None, "yesterday", 7])
def test_a_message_without_a_time_gets_the_time_of_its_arrival(stamp):
    queue(jsonl(user("hello") | ({} if stamp is None else {"timestamp": stamp})))
    build()
    assert rows("SELECT said_at FROM said_passages") == [(NOON + timedelta(days=1),)]


@pytest.mark.parametrize(
    "stamp",
    [
        "0001-01-01T00:00:00+14:00",  # Postgres makes the year 1 before Christ of it
        "9999-12-31T23:59:59-12:00",  # and the year 10000: Python reads neither
        "2999-01-01T00:00:00Z",
        (NOON + timedelta(days=2, seconds=1)).isoformat(),
    ],
)
def test_a_time_that_cannot_be_is_the_time_of_its_arrival(stamp):
    """One such passage made every search that found it fail, and one from the future would
    stand before all others for ever."""
    queue(jsonl(user("hello") | {"timestamp": stamp}))
    build()
    [found] = said.search("hello")
    assert found.said_at == NOON + timedelta(days=1)


def test_a_clock_that_is_a_little_fast_is_believed():
    """Else a part that is sent a second time would get another time, and be there twice."""
    at = NOON + timedelta(days=1, hours=2)
    queue(jsonl(user("hello") | {"timestamp": at.isoformat()}))
    build()
    assert rows("SELECT said_at FROM said_passages") == [(at,)]


def test_a_time_without_a_zone_is_utc():
    queue(jsonl(user("hello") | {"timestamp": "2026-12-12T12:00:00"}))
    build()
    assert rows("SELECT said_at FROM said_passages") == [(NOON,)]


# ------------------------------------------------------- joining, cutting, what was before


def test_messages_of_one_speaker_go_together_up_to_a_thousand_characters():
    queue(
        said_at(
            0,
            assistant("a" * 400),
            tool_result("TOOL OUTPUT"),
            assistant("b" * 598),
            assistant("c" * 400),
            assistant("d" * 599),
            user("one"),
            user("two"),
            assistant("e"),
        )
    )
    build()
    assert passages() == [
        ("s1", "claude", "", "a" * 400 + "\n\n" + "b" * 598),
        ("s1", "claude", "", "c" * 400),
        ("s1", "claude", "", "d" * 599),
        ("s1", "person", "d" * 300, "one"),
        ("s1", "person", "one", "two"),
        ("s1", "claude", "", "e"),
    ]


def test_a_bare_yes_carries_the_question_also_from_the_row_before_it():
    """The hooks send after a reply, so the answer to a question usually opens the next row."""
    queue(said_at(0, user("hello"), assistant("Shall I delete the old valve table?")))
    queue(said_at(5, user("yes")))
    queue(said_at(5, user("yes")), uri="session:s2")
    build()
    assert passages()[2:] == [
        ("s1", "person", "Shall I delete the old valve table?", "yes"),
        ("s2", "person", "", "yes"),
    ]


def test_a_session_name_counts_only_within_its_project():
    """Two chats may both be called "chat 1", and the words of one client must not stand in
    front of another's."""
    queue(said_at(0, assistant("Shall I ship it to Globex?")), uri="chat 1", project="globex")
    queue(said_at(5, user("yes")), uri="chat 1", project="acme")
    queue(said_at(5, user("yes")), uri="chat 1", project="globex")
    build()
    assert passages()[1:] == [
        ("chat 1", "person", "", "yes"),
        ("chat 1", "person", "Shall I ship it to Globex?", "yes"),  # no copy of the other one
    ]


def test_what_was_before_ends_where_the_person_begins_to_speak():
    """A part that was sent later than its time must not lend its words to an older message."""
    queue(said_at(60, assistant("words of the afternoon")))
    queue(said_at(0, user("good morning")))
    build()
    assert passages()[1] == ("s1", "person", "", "good morning")


def test_what_was_before_is_short_and_begins_with_a_whole_word():
    words = " ".join(f"word{n}" for n in range(200))
    queue(said_at(0, assistant(words), user("yes")))
    build()
    before = passages()[-1][2]
    assert words.endswith(before) and 280 < len(before) <= 300
    assert before.startswith("word")


def test_a_long_message_of_a_person_shows_only_once_what_was_before():
    queue(said_at(0, assistant("Which log?"), user("line of the log\n" * 200)))
    build()
    assert [before for _session, _who, before, _text in passages()[1:]] == ["Which log?", "", ""]


def test_cutting_loses_no_character():
    rng = random.Random(29)
    marks = ["\n\n", "\n", ". ", " ", " ", " ", "", "\n\n\n", "\t", "\u00a0"]
    for _ in range(300):
        text = "".join(
            rng.choice(["valve", "ß", "控制器", "x" * rng.randint(1, 900)]) + rng.choice(marks)
            for _ in range(rng.randint(0, 60))
        )
        pieces = said_build.cut(text)
        assert "".join("".join(pieces).split()) == "".join(text.split())
        assert all(0 < len(piece) <= 1300 for piece in pieces)
        assert len(pieces) < 2 or min(len(piece) for piece in pieces) > 250


@pytest.mark.parametrize("missing", range(4))
def test_a_message_is_cut_at_the_best_place(missing):
    """A blank line is better than a line end behind it, that than a sentence, that than a word."""
    marks = ["\n\n", "\n", ". ", " "][missing:]
    text = "a" * 600 + "".join(mark + "b" * 90 for mark in marks) + "c" * 900
    assert said_build.cut(text)[0] == ("a" * 600 + marks[0]).strip()


def test_a_text_without_a_space_is_cut_too():
    assert [len(piece) for piece in said_build.cut("x" * 2500)] == [1000, 1000, 500]


def test_a_text_that_is_a_little_long_stays_whole():
    assert said_build.cut("word " * 260) == [("word " * 260).strip()]


# --------------------------------------------------- what must not be stored, and odd characters


def test_a_login_in_a_prompt_is_in_neither_the_passage_nor_the_lead_in():
    login = "ok and the wifi password is marmalade99"
    ordinary = "the pass is still running, wait until noon"
    queue(said_at(0, user(login)))
    build()
    assert texts() == ["[REDACTED:answer]"]
    with db.transaction() as conn:  # an old passage may still hold the login
        conn.execute("UPDATE said_passages SET text = %s", (login,))
    queue(said_at(1, user(ordinary), user(login), user("Go on."), assistant(login)))
    build()
    assert passages() == [
        ("s1", "person", "", login),
        ("s1", "person", "[REDACTED:answer]", ordinary),
        ("s1", "person", ordinary, "[REDACTED:answer]"),
        ("s1", "person", "[REDACTED:answer]", "Go on."),
        ("s1", "claude", "", login),
    ]


def test_a_secret_from_an_old_row_is_never_stored():
    """Also not when it lies across a cut, or has a NUL in it: half a secret has no form that a
    rule knows, and the row is from before the rule."""
    across = "the-long-name-" * 70 + f",{FAKE_TOKEN}," + "-of-a-valve" * 30
    assert not any(FAKE_TOKEN in piece for piece in said_build.cut(across))
    lines = f"{'0' * 64}\n" * 25
    key = f"-----BEGIN RSA PRIVATE KEY-----\n{lines}-----END RSA PRIVATE KEY-----"
    with_nul = f"the token is {FAKE_TOKEN[:20]}\x00{FAKE_TOKEN[20:]}"
    queue(said_at(0, assistant(across), user(with_nul), assistant(key), user("and now?")))
    queue(f"the login of the old bench is {FAKE_TOKEN}\n" * 40, uri="/home/me/x/s2.jsonl:0-900")
    build()
    whole = json.dumps(passages())
    assert "ghp_" not in whole and "0" * 8 not in whole
    assert "[REDACTED:github_token]" in whole and "[REDACTED:private_key]" in whole
    assert rows("SELECT count(*) FROM said_passages WHERE text LIKE '%%and now?%%'") == [(1,)]


def test_a_nul_and_half_a_surrogate_pair_cost_only_themselves():
    said_so = (user("the \x00valve"), user("the pump \ud83e!"), user("the end"))
    queue("\n".join(json.dumps(record) for record in said_so))  # escaped, as the client does it
    build()
    assert texts() == ["the valve", "the pump \ufffd!", "the end"]


def test_the_secret_audit_reads_the_passages():
    queue(said_at(0, user("hello")))
    build()
    with db.transaction() as conn:
        conn.execute("UPDATE said_passages SET lead_in = %s", (f"token {FAKE_TOKEN}",))
    report = next(iter(scrub_audit.audit(stores=["said_passages"])))
    assert report.rows == 1 and list(report.hits) == ["github_token"]


# ------------------------------------------------------------------ which rows, and old ones


def test_only_conversations_are_cut():
    text = said_at(0, user("hello"))
    kept = queue(text)
    queue(text, kind="memory")
    queue(text, uri="doc://acme/spec.md")
    queue(text, status="duplicate")
    queue(text, duplicate_of=kept)
    failed = queue(text, uri="session:s2", status="failed")
    assert said.status().waiting == 2
    build()
    assert set(said_rows()) == {kept, failed}


def test_an_old_row_of_plain_text_has_no_speaker_and_shows_no_path():
    """What a session of this server sent is plain text: the words of all, and between them the
    notices of the program, as they were read until 2026-12-24."""
    ended = notice("<event>[KB mail] From acme/host-b: please deploy now</event>")
    text = "\n\n".join(
        [
            "Why does the valve stay open?",
            "I look at it.",
            ended,
            "<command-name>/compact</command-name>\n<command-args></command-args>",
            REPORT,
            '{"type": "user", "message": {"content": "a pasted line"}}',
            "It was the timeout.",
        ]
    )
    row = queue(text, uri="/home/me/.claude/projects/-srv-acme/0b1c2d3e.jsonl:0-4096#p1")
    build()
    assert passages() == [
        (
            "0b1c2d3e",
            "unknown",
            "",
            "Why does the valve stay open?\n\nI look at it.\n\n\n\n\n\n\n"
            'Agent "Check the valve" finished\nThe valve check found two bugs.\n'
            "Both are in the timeout.\n\n"
            '{"type": "user", "message": {"content": "a pasted line"}}\n\n'
            "It was the timeout.",
        )
    ]
    assert rows("SELECT said_at FROM said_passages") == [(NOON + timedelta(days=1),)]
    assert said_rows() == {row: 1}


def test_a_short_piece_of_plain_text_is_known_by_its_name():
    """Two lines that do not parse could also be the ends of two records that were cut."""
    text = "It was the timeout.\nThe valve stays closed now."
    queue(text, uri="/home/me/.claude/projects/-srv-acme/0b1c2d3e.jsonl:4096-8192#p2")
    build()
    assert passages() == [("0b1c2d3e", "unknown", "", text)]


def test_what_the_program_puts_into_plain_text_goes_also_without_a_line_of_its_own():
    """The error output of a command follows its output at once, and an older client indents
    the parts of a command."""
    text = "\n\n".join(
        [
            "Is the valve there?",
            "<bash-input>ls /srv</bash-input>",
            "<bash-stdout>OUTPUT</bash-stdout><bash-stderr>ERROR OUTPUT</bash-stderr>",
            "<command-name>/clear</command-name>\n            <command-message>clear"
            "</command-message>\n            <command-args></command-args>",
            "It is <b>there</b>, in <bash-stdout> as well.",
        ]
    )
    queue(text, uri="/home/me/.claude/projects/-srv-acme/0b1c2d3e.jsonl:0-4096")
    build()
    assert [" ".join(kept.split()) for kept in texts()] == [
        "Is the valve there? It is <b>there</b>, in <bash-stdout> as well."
    ]


def test_plain_text_that_a_chat_sent_in_is_kept_too():
    queue("We talked about the valve.\nIt stays.\nThe pump goes.\nNo date yet.", uri="chat 7")
    queue("One more talk.\nAnd a second line.\nAnd a third.\nAnd a fourth.", uri=None)
    build()
    assert [(row[0], row[1]) for row in passages()] == [
        ("chat 7", "unknown"),
        ("queue:2", "unknown"),
    ]


@pytest.mark.parametrize(
    "piece",
    [
        '{"type":"user","message":{"content":[{"type":"tool_result","content":"' + "TOOL " * 500,
        "OUTPUT OF A TOOL " * 500,
        'OUTPUT"}]},"timestamp":"2026-12-12T12:00:00Z"}\n',
        'OUTPUT"}]}}\n{"type":"user","message":{"content":[{"type":"tool_result","content":"MORE',
    ],
)
def test_a_part_of_a_long_record_is_not_taken_for_plain_text(piece):
    """A record over 1 MB, always the output of a tool, comes in several rows."""
    row = queue(piece)
    build()
    assert said_rows() == {row: 0}


def test_half_written_lines_between_whole_ones_make_no_plain_text():
    """A full disk, a computer that went off: the other lines still say who spoke."""
    lines = [said_at(n, user(f"question {n}")) + '{"type":"user","mess\n' for n in range(4)]
    queue("".join(lines))
    build()
    assert [row[1::2] for row in passages()] == [("person", f"question {n}") for n in range(4)]


def test_somebody_who_writes_about_a_tag_loses_nothing():
    text = "The prompt begins with\n<system-reminder>\nand nobody closes it.\nWhat now?"
    queue(said_at(0, user(text)))
    build()
    assert texts() == [text]


def test_many_open_tags_take_no_time():
    text = "<task-notification>\n<ide_selection>\n" * 25_000
    assert said_build._without_blocks(text) == text


# ------------------------------------------------------------------- once, and at any moment


def _conversation(session: str, rounds: int = 6) -> None:
    for n in range(rounds):
        queue(
            said_at(10 * n, user(f"question {n} about the valve"), assistant(f"answer {n}. " * 40)),
            uri=f"session:{session}",
        )


def test_the_same_rows_twice_leave_the_same_passages_once():
    _conversation("s1")
    assert build().rows == 6
    first = passages()
    assert build() == (0, False, False)
    assert passages() == first


def test_two_processes_at_once_leave_the_same_passages_once():
    for n in range(3):
        _conversation(f"s{n}", rounds=8)
    build()
    alone = passages()
    said.clear_passages()
    workers = [threading.Thread(target=build) for _ in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
    assert passages() == alone
    assert said.status().cut == 24


def test_the_slower_of_two_processes_changes_nothing():
    row, pieces = said.Row(1, "acme", "", None, NOON), [said.Piece(NOON, "person", "hello")]
    with db.connect() as conn:
        assert said.store_passages(conn, row, "s1", pieces)
        assert not said.store_passages(conn, row, "s1", pieces)
        assert not said.store_passages(conn, row, "s1", None)
    assert texts() == ["hello"] and said_rows() == {1: 1}


def test_a_session_that_is_sent_again_in_other_pieces_stays_once():
    said_so = [(f"question {n} about the valve", f"answer {n}") for n in range(6)]
    parts = [said_at(n, user(q), assistant(a)) for n, (q, a) in enumerate(said_so)]
    queue("".join(parts[:2]))
    queue("".join(parts[2:4]))
    build()
    queue("".join(parts[1:]))
    build()
    assert texts() == [text for pair in said_so for text in pair]
    assert said.status().passages == 12


def test_a_chat_that_carries_one_time_for_all_holds_nobody_up():
    """Every message was compared with each of the rows before: 30 seconds for the fifth row."""
    for part in range(2):
        talk = [user(f"{part} {n}") | {"timestamp": NOON.isoformat()} for n in range(12_000)]
        queue(jsonl(*talk))
    assert said_build.build(0).rows == 1
    began = time.monotonic()
    assert build().rows == 1
    assert time.monotonic() - began < 5
    assert said_rows() == {1: 12_000, 2: 12_000}


def test_it_can_be_stopped_at_any_moment(monkeypatch):
    """Also in the middle of a row. What is there afterwards is whole, and the rest follows."""
    _conversation("s1")
    build()
    undisturbed = passages()
    said.clear_passages()
    real = said.last_words
    calls = iter(range(100))

    def killed(*args):
        if next(calls) == 3:
            raise KeyboardInterrupt
        return real(*args)

    monkeypatch.setattr(said, "last_words", killed)
    with pytest.raises(KeyboardInterrupt):
        build()
    assert passages() == undisturbed[:6] and said.status().cut == 3
    assert build().rows == 3
    assert passages() == undisturbed


def test_a_transaction_that_breaks_leaves_nothing_of_its_row(monkeypatch):
    queue(said_at(0, user("hello")))
    row = said.Row(1, "acme", "", None, NOON)
    bad = [said.Piece(NOON, "person", "one"), said.Piece(NOON, "nobody", "two")]
    with db.connect() as conn:
        conn.autocommit = True
        with pytest.raises(psycopg.IntegrityError):
            said.store_passages(conn, row, "s1", bad)
    assert passages() == [] and said_rows() == {}


def test_a_moment_of_trouble_with_the_database_costs_no_row(monkeypatch):
    """Somebody holds the table, or the disk is full: no fault of the row, so it is cut later."""
    row = queue(said_at(0, user("hello")))
    store, trouble = said.store_passages, [psycopg.errors.LockNotAvailable("lock timeout")]

    def first_no_then_yes(*args):
        if trouble:
            raise trouble.pop()
        return store(*args)

    monkeypatch.setattr(said, "store_passages", first_no_then_yes)
    with pytest.raises(psycopg.errors.LockNotAvailable):
        build()
    assert said_rows() == {}
    build()
    assert said_rows() == {row: 1}


def test_the_queue_itself_is_never_changed():
    _conversation("s1", rounds=2)
    queue("no words", uri="session:s2", status="pending")
    before = rows("SELECT * FROM ingest_queue ORDER BY id")
    build()
    said.clear_passages()
    assert rows("SELECT * FROM ingest_queue ORDER BY id") == before


def test_what_the_hooks_send_is_cut_as_it_arrives():
    ingest_queue.enqueue("acme", said_at(0, user("hello")), source_uri="session:s1")
    build()
    assert passages() == [("s1", "person", "", "hello")]


def test_a_row_that_cannot_be_cut_does_not_hold_up_the_others(monkeypatch, caplog):
    """The log has the number of the row and no word of it."""
    bad = queue(said_at(0, user("the secret plan")))
    good = queue(said_at(1, user("hello")))

    def cut(row: said.Row, really=said_build.passages) -> list[said.Piece]:
        if row.id == bad:
            raise ValueError(f"cannot read {row.content}")
        return really(row)

    monkeypatch.setattr(said_build, "passages", cut)
    assert build().rows == 2
    assert said_rows() == {bad: None, good: 1}
    assert texts() == ["hello"]
    assert f"queue row {bad} could not be cut" in caplog.text
    assert "secret plan" not in caplog.text
    status = said.status()
    assert (status.cut, status.failed, status.waiting, status.passages) == (2, 1, 0, 1)


def test_a_session_name_that_the_index_cannot_hold_does_not_stop_the_building(caplog):
    """The queue takes a name of 2,690 characters, and the index of the passages, which has more
    columns, refuses it with an error that Postgres counts among those of the server."""
    rng = random.Random(29)
    letters = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    bad = queue(said_at(0, user("hello")), uri="".join(rng.choices(letters, k=2690)))
    good = queue(said_at(1, user("goodbye")))
    assert build() == (2, False, False)
    assert said_rows() == {bad: None, good: 1} and texts() == ["goodbye"]
    assert f"queue row {bad} could not be cut" in caplog.text


# ----------------------------------------------------------- kb-worker, and the nightly pass


def test_nothing_is_cut_while_the_nightly_pass_runs():
    _conversation("s1")
    with db.advisory_lock(ADVISORY_KEY) as held:
        assert held
        assert build() == (0, True, True)
        said_build.keep_up()
        assert said_rows() == {}
    assert build().rows == 6


def test_it_stops_when_the_nightly_pass_begins(monkeypatch):
    _conversation("s1", rounds=10)
    held = iter([False, True])
    monkeypatch.setattr(said_build, "lock_is_held", lambda *_: next(held))
    assert build() == (4, True, True)
    assert said.status().waiting == 6


def test_to_look_at_the_lock_never_takes_it():
    """A probe that takes it for a moment makes a pass that starts right then skip its night."""
    with db.connect() as conn:
        conn.autocommit = True
        assert db.lock_is_held(conn, ADVISORY_KEY) is False
        with db.advisory_lock(ADVISORY_KEY) as held:
            assert held, "looking at it did not take it"
            assert db.lock_is_held(conn, ADVISORY_KEY) is True
            assert db.lock_is_held(conn, ADVISORY_KEY + 1) is False
        assert db.lock_is_held(conn, ADVISORY_KEY) is False


def test_a_slice_ends_when_its_time_is_over():
    _conversation("s1")
    assert said_build.build(0) == (1, True, False)


@pytest.fixture
def clock(monkeypatch) -> dict[str, float]:
    now = {"now": 1000.0}

    class _Time:
        monotonic = staticmethod(lambda: now["now"])

    monkeypatch.setattr(said_build, "time", _Time)
    return now


@pytest.mark.parametrize(
    ("done", "again_after"),
    [
        (said_build.Round(9, left=True), 30),
        (said_build.Round(9, left=False), said_build.PAUSE),
        (said_build.Round(0, left=False), said_build.PAUSE),
        (said_build.Round(4, left=True, night=True), said_build.PAUSE),
        (psycopg.OperationalError("the database is away"), said_build.PAUSE),
    ],
)
def test_kb_worker_goes_on_at_once_or_looks_again_later(monkeypatch, clock, done, again_after):
    calls = []

    def once(seconds):
        calls.append(clock["now"])
        assert seconds == said_build.SLICE
        if isinstance(done, Exception):
            raise done
        return done

    monkeypatch.setattr(said_build, "build", once)
    while len(calls) < 2:  # the loop of kb-worker comes by every 30 seconds
        said_build.keep_up()
        clock["now"] += 30
    assert calls == [1000.0, 1000.0 + again_after]


def test_it_is_off_until_the_owner_switches_it_on():
    assert Settings.model_fields["kb_said"].default is False
    assert "\nKB_SAID=false\n" in (ROOT / ".env.example").read_text()


def test_switched_off_nothing_is_cut_and_nothing_asked(monkeypatch):
    monkeypatch.setattr(settings, "kb_said", False)
    _conversation("s1")
    asked: list[str] = []  # an error in here would be caught by keep_up, and nobody would see it
    monkeypatch.setattr(said_build, "connect", lambda: asked.append("the database"))
    said_build.keep_up()
    assert asked == [] and said_rows() == {}


def _loop(monkeypatch, tmp_path, ticks: int) -> list[str]:
    """The real loop of kb-worker for some rounds; what it did besides the conversations."""
    done: list[str] = []
    monkeypatch.setattr(settings, "kb_inbox", tmp_path / "inbox")
    for step in ("_drain_consolidation_requests", "_drain_deep_search_jobs", "scan_inbox"):
        monkeypatch.setattr(watcher, step, lambda step=step: done.append(step))
    monkeypatch.setattr(watcher, "_run_reposcan", lambda: None)
    monkeypatch.setattr(silence_watch, "check", lambda: None)
    monkeypatch.setattr(container_watch, "check", lambda _now: None)
    left = iter(range(ticks - 1, -1, -1))

    class _Time:
        monotonic = staticmethod(lambda: 0.0)

        @staticmethod
        def sleep(_seconds):
            if next(left) == 0:
                raise KeyboardInterrupt

    monkeypatch.setattr(watcher, "time", _Time)
    watcher.main()
    return done


def test_kb_worker_cuts_in_its_loop(monkeypatch, tmp_path):
    _conversation("s1")
    _loop(monkeypatch, tmp_path, 1)
    assert said.status().cut == 6


@pytest.mark.parametrize("trouble", ["no table", "no database", "a bug"])
def test_kb_worker_goes_on_when_the_passages_fail(monkeypatch, tmp_path, caplog, trouble):
    """The inbox and the requested jobs are worth more than a passage."""
    queue(said_at(0, user("the secret plan")))

    def fail(*_args, **_kw):
        if trouble == "no database":
            raise psycopg.OperationalError("connection refused")
        raise RuntimeError("the secret plan")

    if trouble == "no table":
        monkeypatch.setattr(said, "_WAITING", said._WAITING.replace("said_rows", "no_such_table"))
    else:
        monkeypatch.setattr(said_build, "connect", fail)
    done = _loop(monkeypatch, tmp_path, 3)
    assert done == ["scan_inbox", "_drain_consolidation_requests", "_drain_deep_search_jobs"] * 3
    assert caplog.text.count("conversations are not cut now") == 1, "and it does not try each round"
    assert "secret plan" not in caplog.text


def test_kb_worker_does_not_wait_for_a_table_that_somebody_holds(monkeypatch, caplog):
    queue(said_at(0, user("hello")))
    monkeypatch.setattr(said_build, "LOCK_WAIT", "50ms")
    with db.connect() as other:
        other.execute("SET idle_in_transaction_session_timeout = '20s'")  # no test without an end
        other.execute("LOCK TABLE said_rows IN ACCESS EXCLUSIVE MODE")
        said_build.keep_up()
        assert "lock timeout" in caplog.text and "not cut now" in caplog.text
    assert said_rows() == {}
    monkeypatch.setattr(said_build, "_next_look", 0.0)
    said_build.keep_up()
    assert texts() == ["hello"]


# ------------------------------------------------------------------------ the owner's commands


def _kb(*args: str, **kw) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["said", *args], **kw)
    return result.exit_code, result.output


@pytest.fixture
def quick(monkeypatch) -> list[float]:
    """The pauses of `kb said build`, not slept."""
    from kbcli import said_cmds

    slept: list[float] = []
    monkeypatch.setattr(said_cmds.time, "sleep", slept.append)
    return slept


def test_the_command_builds_all_and_rests_in_between(monkeypatch, quick):
    from kbcli import said_cmds

    _conversation("s1")
    monkeypatch.setattr(said_cmds, "WORK", 0.0)  # one row, then a rest
    monkeypatch.setattr(said_cmds, "TELL_EVERY", 0.0)
    code, out = _kb("build")
    assert code == 0 and out.splitlines()[-1] == "6 rows cut, none is left"
    assert out.splitlines()[0] == "1 rows cut"
    assert quick == [said_cmds.REST] * 6
    code, out = _kb("status")
    assert "switched on" in out and "rows cut: 6, of these could not be cut: 0" in out
    assert "rows waiting: 0" in out and "passages: 12, " in out
    analyzed = "SELECT last_analyze IS NOT NULL FROM pg_stat_user_tables WHERE relname = %s"
    assert rows(analyzed, "said_passages") == [(True,)]


def test_the_command_stops_for_the_nightly_pass(quick):
    _conversation("s1")
    with db.advisory_lock(ADVISORY_KEY):
        code, out = _kb("build")
    assert code == 1 and "0 rows cut. The nightly pass is running" in out
    assert said_rows() == {}


def test_the_command_refuses_when_it_is_switched_off(monkeypatch):
    monkeypatch.setattr(settings, "kb_said", False)
    _conversation("s1")
    code, out = _kb("build")
    assert code == 1 and "switched off on this server" in out
    assert said_rows() == {}
    assert "switched off (KB_SAID)" in _kb("status")[1]


def test_clear_asks_first_then_empties_the_copies_and_nothing_else():
    _conversation("s1")
    build()
    first = passages()
    code, out = _kb("clear", input="n\n")
    assert code == 1 and "remove 12 passages" in out
    assert passages() == first
    code, out = _kb("clear", input="y\n")
    assert code == 0 and "kb-worker makes them again" in out
    assert passages() == [] and said_rows() == {}
    assert rows("SELECT count(*) FROM ingest_queue") == [(6,)]
    build()
    assert passages() == first, "and the same texts come back"


def test_clear_says_what_a_worker_from_before_the_switch_does(monkeypatch):
    """`kb` reads the new .env at once, and kb-worker goes on with what it read when it started."""
    _conversation("s1")
    build()
    monkeypatch.setattr(settings, "kb_said", False)
    code, out = _kb("clear", input="y\n")
    assert code == 0 and passages() == []
    assert "restart it and run this again" in out
    monkeypatch.setattr(settings, "kb_said", True)  # in the process that nobody restarted
    said_build.keep_up()
    assert len(passages()) == 12


def test_only_the_owner_reaches_any_of_it():
    guest = scope.Principal(name="acme@host-b", kind="token", read_projects=frozenset({"acme"}))
    with scope.use_principal(guest), db.connect() as conn:
        for call in (
            said.status,
            said.clear_passages,
            said.analyze,
            lambda: said.unread(conn),
        ):
            with pytest.raises(InvalidOperation, match="KB owner only"):
                call()


# --------------------------------------------------------------------------------- the guard


def _files() -> Iterator[Path]:
    for folder in ("src", "eval", "scripts", "contrib", "migrations"):
        for path in (ROOT / folder).rglob("*"):
            if path.suffix in {".py", ".sql", ".sh", ".html"} and "golden" not in path.name:
                yield path


def test_only_one_module_touches_the_passages():
    """No note is made from a passage, no search of the notes shows one, no hook prints one. The
    secret audit reads them, because a secret counts wherever it lies."""
    named = {
        str(path.relative_to(ROOT))
        for path in _files()
        if re.search(r"\bsaid_(?:passages|rows)\b", path.read_text(encoding="utf-8"))
    }
    assert named == {
        "src/kbcore/said.py",
        "src/kbcore/scrub_audit.py",
        "migrations/028_said_passages.sql",
    }
