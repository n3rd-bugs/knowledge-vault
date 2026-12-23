"""The OR search of a long query looks for its rarest words (kbcore.search_words).

It has 12 places. Postgres hands out a query's words in alphabetical order, so a cut before
any frequency is known kept "after, also, and" and dropped the topic of the prompt.

Real DB in kb_test via the `kb` fixture. Chunks go in directly and without an embedding, so
only the keyword leg can find them. ANALYZE runs inside a transaction that is rolled back:
statistics would outlive the fixture's TRUNCATE and reach other tests.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from itertools import count

import psycopg
import pytest

from kbcore import db, search_legs, search_words
from kbcore.search import _filters
from kbcore.search_legs import MAX_OR_LEXEMES, _keyword_leg

pytestmark = pytest.mark.usefixtures("kb")

PROJECT = "or-words"
# 14 words that all sort before the topic, and are longer than it.
COMMON = [f"acommonword{c}" for c in "abcdefghijklmn"]
_hashes = count()


@contextmanager
def _corpus() -> Iterator[psycopg.Connection]:
    """An open transaction with the project in it, rolled back at the end."""
    with db.connect() as conn:
        conn.execute("INSERT INTO projects (name, domain) VALUES (%s, 'web')", (PROJECT,))
        yield conn
        conn.rollback()


def _item(conn: psycopg.Connection, text: str) -> int:
    item_id = conn.execute(
        "INSERT INTO items (project, type, title, body) VALUES (%s, 'note', 't', %s) RETURNING id",
        (PROJECT, text),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO chunks (item_id, ord, text, text_hash) VALUES (%s, 0, %s, %s)",
        (item_id, text, f"words-{next(_hashes)}"),
    )
    return item_id


def _leg(conn: psycopg.Connection, query: str) -> list[int]:
    where = _filters(None, None, None, None, ["active"], None)
    return [item_id for item_id, _text in _keyword_leg(conn, query, *where)]


def _statistics_reads(conn: psycopg.Connection, monkeypatch) -> list[list[str]]:
    reads: list[list[str]] = []
    real = search_words._common_words

    def spy(c, lexemes):
        reads.append(lexemes)
        return real(c, lexemes)

    monkeypatch.setattr(search_words, "_common_words", spy)
    return reads


def _or_words(monkeypatch) -> list[list[str]]:
    """The word lists handed to the OR search."""
    given: list[list[str]] = []
    real = search_legs._or_coverage_rows

    def spy(conn, lexemes, where, params):
        given.append(lexemes)
        return real(conn, lexemes, where, params)

    monkeypatch.setattr(search_legs, "_or_coverage_rows", spy)
    return given


def test_with_statistics_a_short_rare_word_beats_long_common_ones():
    """``zq`` is the shortest word and the last in the alphabet: only its frequency can save it."""
    with _corpus() as conn:
        for n in range(60):
            _item(conn, f"{' '.join(COMMON)} filler{n}")
        answer = _item(conn, "zq answer")
        conn.execute("ANALYZE chunks")

        assert _leg(conn, " ".join([*COMMON, "zq"])) == [answer]


def test_the_candidates_come_rarest_first_then_longest_then_alphabetical():
    with _corpus() as conn:
        for n in range(40):
            half = "half" if n % 2 else ""
            tenth = "tenth" if n % 10 == 0 else ""
            _item(conn, f"everywhere {half} {tenth}")
        conn.execute("ANALYZE chunks")

        got = search_words.or_candidates(
            conn, ["bbb", "everywhere", "half", "aaa", "unknown", "tenth"], 3
        )

    assert got == ["unknown", "aaa", "bbb", "tenth", "half", "everywhere"]


def test_common_words_beyond_the_places_are_not_counted_at_all():
    """Each candidate costs an exact count, and the count of a common word is the slow one."""
    with _corpus() as conn:
        for n in range(20):
            _item(conn, " ".join(w for i, w in enumerate(COMMON) if n >= i))
        conn.execute("ANALYZE chunks")

        got = search_words.or_candidates(conn, [*COMMON, "zq"], 5)

    assert got[0] == "zq"
    assert got[1:] == COMMON[:-6:-1], "the five rarest of the words that do occur"


def test_with_no_statistics_the_longest_words_win(monkeypatch):
    monkeypatch.setattr(search_words, "_common_words", lambda conn, lexemes: {})
    words = [f"w{n:02}" for n in range(30)]
    got = search_words.or_candidates(None, [*words, "zlongest", "zlonger"], MAX_OR_LEXEMES)
    assert got[:3] == ["zlongest", "zlonger", "w00"]
    assert len(got) == search_words.MAX_UNLISTED


def test_a_log_full_of_unknown_names_does_not_push_out_the_words_that_occur():
    """More unknown names than candidates, each longer than the topic. The statistics know
    the topic, so it is searched; before, all candidates occurred nowhere."""
    unknown = [f"unknownsymbol{n:02}" for n in range(search_words.MAX_UNLISTED + 6)]
    with _corpus() as conn:
        answers = {_item(conn, "zq answer") for _ in range(4)}
        for n in range(30):
            _item(conn, f"filler{n}")
        conn.execute("ANALYZE chunks")
        assert "zq" in search_words._common_words(conn, ["zq"]), "the premise: it is listed"

        assert set(_leg(conn, " ".join([*unknown, "zq"]))) == answers


def test_words_that_occur_nowhere_take_no_place(monkeypatch):
    """12 typos, each longer than the real word and none of them in the statistics."""
    typos = [f"misspelledword{c}" for c in "abcdefghijkl"]
    given = _or_words(monkeypatch)
    with _corpus() as conn:
        answer = _item(conn, "zq answer")

        assert _leg(conn, " ".join([*typos, "zq"])) == [answer]
    assert given[0][-1] == "zq", "the premise: the typos rank ahead of it"


def test_a_long_query_of_common_words_and_a_typo_still_finds_something():
    """The word that occurs nowhere must not pass for a rare word either: then the rule for
    all-common queries would not apply, and the leg would search for the typo alone."""
    with _corpus() as conn:
        for n in range(30):
            _item(conn, " ".join(w for i, w in enumerate(COMMON) if i % 2 == n % 2))

        assert _leg(conn, " ".join([*COMMON, "misspelledword"]))


def test_a_query_that_fits_the_places_is_searched_exactly_as_before(monkeypatch):
    """The nightly search test measures such queries. Twelve lexemes: no statistics are read,
    and all twelve reach the OR search in the order Postgres gives them."""
    given = _or_words(monkeypatch)
    query = "zeta mike alpha lima bravo kilo charlie juliet delta india echo misspelled"
    with _corpus() as conn:
        reads = _statistics_reads(conn, monkeypatch)
        three = _item(conn, "alpha bravo charlie")
        two = _item(conn, "zeta mike")
        one = _item(conn, "kilo")
        for n in range(30):
            _item(conn, f"filler {n}")
        conn.execute("ANALYZE chunks")

        assert _leg(conn, query) == [three, two, one]
        assert reads == []
        assert given == [sorted(query.split())]

        _leg(conn, f"{query} thirteenth")
        assert len(reads) == 1, "one lexeme more, and they are ranked"


def test_a_short_question_with_compound_names_counts_as_a_long_one(monkeypatch):
    """The limit is on LEXEMES: Postgres splits a hyphenated name and a date into several, so
    these 11 words are more than 12 and are ranked, unlike 11 plain ones."""
    with _corpus() as conn:
        reads = _statistics_reads(conn, monkeypatch)
        _leg(conn, "why does the acme-relay unit on 2026-01-02 return 503 after re-pairing")
        assert len(reads) == 1 and len(reads[0]) > MAX_OR_LEXEMES
        _leg(conn, "why does the acme unit on monday return errors after pairing")
        assert len(reads) == 1


def test_a_date_or_a_negative_number_is_never_searched_as_not():
    """Postgres makes 2026, -12 and -17 of a date. Read once more as a search expression,
    "-17" means NOT 17: the search counted nearly every chunk for it, and a query of dates
    alone answered with items that have nothing to do with them."""
    with _corpus() as conn:
        other = _item(conn, "the gearbox of the crane needs new oil")
        dated = _item(conn, "the release of 2026-12-17 broke the export")
        signal = _item(conn, "the receiver measured -71 dBm on the roof")
        assert _leg(conn, "2026-12-17 2026-11-23") == [dated]
        assert _leg(conn, "measured -71 dBm") == [signal], "the first search reads no NOT either"
        found = _leg(conn, "what broke between 2026-12-17 and 2026-12-19 at -71 dBm")
        assert set(found) >= {dated, signal} and other not in found


def test_only_a_minus_before_a_number_is_taken_away():
    plain = search_words.without_signs
    assert plain("-71 dBm at 2026-12-17, -4.5 V and x-3") == "71 dBm at 2026-12-17, 4.5 V and x-3"
    assert plain('export -csv "a -b" --flag') == 'export -csv "a -b" --flag'


@pytest.mark.parametrize(
    "query",
    [
        "O'Brien's note about C:\\\\temp and it''s path",
        "back\\slash 'quoted' & | ! ( ) :* <->",
        "!!! ??? ---",
        "کنٹرولر 控制器 контроллер",
        "' OR 1=1 --",
    ],
)
def test_no_query_can_break_the_exact_word_search(query):
    with _corpus() as conn:
        _item(conn, "O'Brien's note about the path")
        assert isinstance(_leg(conn, f"{query} {query}"), list)


def test_a_short_query_keeps_a_word_that_occurs_nowhere():
    """Up to 12 lexemes the counting is unchanged too: with the unknown word kept, the rule for
    all-common queries stays off, as it always did."""
    with _corpus() as conn:
        for n in range(30):
            _item(conn, "qthe qof chatter" if n % 2 else "filler")

        assert _leg(conn, "qthe qof misspelled") == []
        assert _leg(conn, "qthe qof"), "the premise: without that word the rule applies"
