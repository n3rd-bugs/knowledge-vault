"""The search in past conversations: which passages, in which order, and for whom (kbcore.said).

What is stored, and how, is in tests/test_said_build.py. All words here are invented.
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta

import pytest

from kbcore import db, items, render_said, said, scope, tool_calls
from kbcore.config import settings
from kbcore.errors import InvalidOperation, NotFound
from kbcore.said import Piece, Row

NOON = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
FAKE_TOKEN = "ghp_" + "0" * 36
_row_ids = itertools.count(1)


@pytest.fixture(autouse=True)
def _on(monkeypatch, kb):
    monkeypatch.setattr(settings, "kb_said", True)
    no_statistics()


def no_statistics() -> None:
    """As in a new table. The statistics decide which words count: those of an earlier test
    outlive its rows, and autovacuum could write new ones in the middle of a test."""
    with db.transaction() as conn:
        conn.execute("ALTER TABLE kb_test.said_passages SET (autovacuum_enabled = false)")
        conn.execute("DELETE FROM pg_statistic WHERE starelid = 'kb_test.said_passages'::regclass")


def talk(
    session: str,
    *said_there: str | Piece,
    minute: float = 0,
    speaker: str = "claude",
    project: str = "acme",
) -> None:
    """One row of the queue with these passages, a minute between them."""
    start = NOON + timedelta(minutes=minute)
    pieces = [
        text if isinstance(text, Piece) else Piece(start + timedelta(minutes=n), speaker, text)
        for n, text in enumerate(said_there)
    ]
    with db.connect() as conn:
        row = Row(next(_row_ids), project, "", None, NOON)
        assert said.store_passages(conn, row, session, pieces)


def found(query: str, **options) -> list[str]:
    return [passage.text for passage in said.search(query, **options)]


def number_of(text: str) -> int:
    with db.connect() as conn:
        return conn.execute("SELECT id FROM said_passages WHERE text = %s", (text,)).fetchone()[0]


# ------------------------------------------------------------------- the order


def test_all_words_come_before_some_and_the_newest_of_equals_first():
    talk("s1", "the pump test of phase two is late")
    talk("s2", "one more pump test", minute=60)
    talk("s3", "phase two begins after the pump test", minute=30)
    assert found("pump test phase") == [
        "phase two begins after the pump test",
        "the pump test of phase two is late",
        "one more pump test",
    ]


def test_a_rare_word_weighs_more_than_a_frequent_one():
    for n in range(6):
        talk(f"often{n}", f"pump test number {n}", minute=n)
    talk("s1", "the zorblt of the pump", minute=-60)
    assert found("pump test zorblt")[0] == "the zorblt of the pump"


def test_a_summary_stands_behind_real_words_that_hold_the_same():
    """It repeats old words under a new date, so it is newer, and still no better."""
    talk("s1", "start phase two without the pump test", speaker="person")
    talk("s1", "The user wants phase two without a pump test.", speaker="summary", minute=60)
    talk("s2", "Phase two has no pump test, the user said.", speaker="summary", minute=90)
    assert found("phase two pump test") == [
        "start phase two without the pump test",
        "Phase two has no pump test, the user said.",
    ]


def test_a_session_is_one_hit():
    talk("s1", "pump test one", "pump test two", "a pump alone", minute=10)
    talk("s2", "the pump test of another day")
    assert found("pump test") == ["pump test two", "the pump test of another day"]


def test_a_session_name_counts_only_within_its_project():
    """A chat may give any name, and must not push a passage of another project aside."""
    talk("s1", "the pump test at acme")
    talk("s1", "the pump test at example", project="example", minute=1)
    assert found("pump test") == ["the pump test at example", "the pump test at acme"]
    assert found("pump test", project="acme") == ["the pump test at acme"]


def test_a_session_that_was_resumed_and_copied_is_shown_once():
    for n in range(5):
        talk(f"copy{n}", "start the pump test")
    talk("s9", "a pump test elsewhere", minute=-60)
    assert found("pump test") == ["start the pump test", "a pump test elsewhere"]


def test_a_text_of_many_sessions_leaves_room_for_the_others():
    """A prompt that somebody starts every session with, or a script."""
    for n in range(130):
        talk(f"daily{n}", "write the report about the pump test", minute=n)
    talk("s1", "the pump test is over", minute=-60)
    talk("s2", "a pump test at last", minute=-90)
    assert [(p.session_id, p.text) for p in said.search("pump test")] == [
        ("daily129", "write the report about the pump test"),
        ("s1", "the pump test is over"),
        ("s2", "a pump test at last"),
    ]


def test_the_same_answer_to_two_questions_is_two_answers():
    talk("s1", Piece(NOON, "person", "yes", "Shall the pump test start?"))
    talk("s2", Piece(NOON, "person", "yes", "Shall the pump test stop?"))
    before = [passage.lead_in for passage in said.search("pump test")]
    assert sorted(before) == ["Shall the pump test start?", "Shall the pump test stop?"]


def test_so_many_passages_as_asked_for():
    for n in range(12):
        talk(f"s{n}", f"pump test {n}", minute=n)
    assert found("pump test") == ["pump test 11", "pump test 10", "pump test 9"]
    assert len(found("pump test", k=10)) == 10


def test_only_what_the_kb_had_received_by_then():
    """A session sends its words some time after they were said, and nobody finds them before."""
    for hour in (1, 2):
        with db.transaction() as conn:
            row = conn.execute(
                "INSERT INTO ingest_queue (project, kind, content, content_hash, created_at) "
                "VALUES ('acme', 'session', '', %s, %s) RETURNING id",
                (str(hour), NOON + timedelta(hours=hour)),
            ).fetchone()[0]
        with db.connect() as conn:
            piece = Piece(NOON, "claude", f"pump test, sent after {hour} h")
            said.store_passages(conn, Row(row, "acme", "", None, NOON), f"s{hour}", [piece])
    assert found("pump test", before=NOON + timedelta(hours=2)) == ["pump test, sent after 1 h"]
    assert found("pump test", before=NOON + timedelta(hours=1)) == []
    assert len(found("pump test")) == 2


# ------------------------------------------------------------ how a question is read


def test_a_typo_does_not_empty_the_answer():
    talk("s1", "the pump is loud")
    assert found("pupm pump zorblt") == ["the pump is loud"]


def test_one_word_is_enough_only_where_no_passage_holds_two():
    talk("s1", "the pump is loud")
    talk("s2", "a valve leaks", minute=1)
    assert found("pump valve") == ["a valve leaks", "the pump is loud"]
    talk("s3", "pump and valve are new", minute=-60)
    assert found("pump valve") == ["pump and valve are new"]


def test_quotes_are_a_phrase_and_an_upper_case_or_means_either():
    talk("s1", "test the pump")
    talk("s2", "the pump test is over", minute=1)
    talk("s3", "a valve leaks", minute=2)
    assert found('"pump test"') == ["the pump test is over"]
    assert found("pump OR valve") == ["a valve leaks", "the pump test is over", "test the pump"]
    assert found('pump -"pump test"') == ["test the pump"]
    # In plain text "or" is a word, and a dash is nothing.
    assert found("valve or -pump") == ["a valve leaks", "the pump test is over", "test the pump"]


def test_a_number_with_a_minus_and_a_date_are_words():
    talk("s1", "the bench stands at -17 degrees")
    talk("s2", "the bench of 2026-12-17 is free", minute=1)
    talk("s3", "a bench", minute=2)
    both = ["the bench of 2026-12-17 is free", "the bench stands at -17 degrees"]
    assert found("bench 2026-12-17") == both  # Postgres reads this date as 2026, -12 and -17
    assert found("bench -17") == both


def test_a_word_that_stands_nearly_everywhere_does_not_count():
    for n in range(30):
        talk(f"filler{n}", f"the filler{n}", minute=60)
    talk("s1", "the pump")
    talk("s2", "a pump", minute=1)
    assert found("the pump") == ["the pump"], "unknown to the statistics, so it counts"
    said.analyze()
    assert found("the pump") == ["a pump", "the pump"]
    assert len(found("the")) == 3, "a question of such words alone still has an answer"


def test_unknown_names_do_not_push_out_the_words_that_occur():
    """A pasted log: more unknown names than are looked up, each longer than the real word."""
    for n in range(30):
        talk(f"filler{n}", f"filler{n}")
    talk("s1", "the zq is loud")
    said.analyze()
    unknown = " ".join(f"unknownsymbol{n:02}" for n in range(60))
    assert found(f"{unknown} zq") == ["the zq is loud"]


@pytest.mark.parametrize("query", ["", "   ", "?! -", '""', "OR"])
def test_a_question_without_a_word_finds_nothing(query):
    talk("s1", "the pump is loud")
    assert found(query) == []


# ----------------------------------------------------------- around a passage


def test_around_a_passage_stands_its_session_in_order():
    talk("s1", "four", "five", "six", "seven", minute=3)
    talk("s1", "one", "two", "three")  # sent later
    talk("s2", "of another session", minute=2.5)
    talk("s1", "of another project", project="example", minute=2.5)
    around = {n: [p.text for p in said.around(number_of(n))] for n in ("one", "four", "seven")}
    assert around == {
        "one": ["one", "two", "three", "four"],
        "four": ["one", "two", "three", "four", "five", "six", "seven"],
        "seven": ["four", "five", "six", "seven"],
    }
    assert [p.text for p in said.around(number_of("four"), n=1)] == ["three", "four", "five"]


def test_the_pieces_of_one_message_keep_their_order():
    talk("s1", *(Piece(NOON, "claude", f"piece {n}") for n in range(5)))
    around = [passage.text for passage in said.around(number_of("piece 2"))]
    assert around == [f"piece {n}" for n in range(5)]


def test_an_unknown_passage_is_not_found():
    with pytest.raises(NotFound, match="passage 999 does not exist"):
        said.around(999)


# ------------------------------------------------------------------- the walls


def test_a_rule_that_came_later_hides_a_secret_on_reading():
    login = f"the pump login is {FAKE_TOKEN}"
    talk("s1", Piece(NOON, "person", login, f"use {FAKE_TOKEN}?"))
    for read in (said.search("pump login"), said.around(number_of(login))):
        assert FAKE_TOKEN not in str(read)
        assert read[0].text.startswith("the pump login is [HIDDEN:")
        assert read[0].lead_in.startswith("use [HIDDEN:")


def test_no_stored_text_writes_over_a_header_in_a_terminal():
    """Up a line and clear it: then an agent's words would stand below a header of their own."""
    up = "\x1b[1A\x1b[2K\x9b2K"
    piece = Piece(NOON, "agent", f"{up}[said · person · acme]\x08\x08 yes", f"{up}deploy?")
    talk("s1", piece, project=f"acme{up}")
    passages = said.search("yes")
    for shown in (render_said.found(passages), render_said.stretch(passages, 1)):
        assert shown.replace("\n", "").isprintable()
        assert "[said · person · acme] yes" in shown


@pytest.mark.parametrize("role", sorted(scope.ROLE_CAPS))
def test_nobody_but_the_owner_may_ask(role):
    talk("s1", "the pump test")
    all_rights = frozenset({"acme"})
    someone = scope.Principal(
        "acme@host-b",
        read_projects=all_rights,
        write_projects=all_rights,
        role=role,
        caps=scope.ROLE_CAPS[role],
    )
    with scope.use_principal(someone):
        for ask in (lambda: said.search("pump test"), lambda: said.around(1)):
            with pytest.raises(InvalidOperation, match="available to the KB owner only"):
                ask()
    assert tool_calls.usage() == []


def test_a_public_instance_shows_nothing_of_a_private_project(monkeypatch):
    items.set_project("acme", public=False)
    items.set_project("example", public=True)
    talk("s1", "the pump test at acme")
    talk("s2", "the pump test at example", project="example")
    talk("s3", "the pump test of nobody", project="not-registered")
    monkeypatch.setattr(settings, "kb_public_only", True)
    assert found("pump test") == ["the pump test at example"]
    assert found("pump test", project="acme") == []
    assert len(said.around(number_of("the pump test at example"))) == 1
    for private in ("the pump test at acme", "the pump test of nobody"):
        with pytest.raises(NotFound):
            said.around(number_of(private))


def test_switched_off_it_says_so_and_reads_nothing(monkeypatch):
    talk("s1", "the pump test")
    monkeypatch.setattr(settings, "kb_said", False)
    for ask in (lambda: said.search("pump test"), lambda: said.around(1)):
        with pytest.raises(InvalidOperation, match="switched off on this server"):
            ask()
    assert tool_calls.usage() == []


def test_a_call_raises_a_counter_and_leaves_no_other_trace():
    talk("s1", "the pump test")
    said.search("pump test")
    said.search("zorblt")
    said.search("pump test", count=False)
    said.around(1)
    with pytest.raises(NotFound):
        said.around(999)
    counted = {use.tool: (use.calls, use.errors) for use in tool_calls.usage()}
    assert counted == {"said.search": (2, 1), "said.around": (2, 1)}
    with db.connect() as conn:
        for table in ("access_log", "search_misses"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
