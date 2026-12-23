"""The OR search of a long query looks for its rarest words (kbcore.search_words).

It has 12 places. Postgres hands out a query's words in alphabetical order, so a cut before
any frequency is known kept "after, also, and" and dropped the topic of the prompt.

Real DB in kb_test via the `kb` fixture. Chunks go in directly and without an embedding, so
only the keyword leg can find them. ANALYZE runs inside a transaction that is rolled back:
statistics would outlive the fixture's TRUNCATE and reach other tests.
"""

from __future__ import annotations

import random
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


@pytest.mark.parametrize(
    "query",
    [
        "kill -9 ollama",
        "exit code -1",
        '"exit code -1"',
        '"exit code -1',
        '"exit code" -1',
        "exit code (-1)",
        "signal -71 dBm",
        "offset -1.5 volts",
        "tail -100 log",
        "- tail -100 log",
        "ollama OR -9",
    ],
)
def test_a_negative_number_finds_the_note_that_has_it(query):
    """The index keeps the minus, so "-9" and "9" are two words. Asked for "9", the first search
    found enough other notes to stop there, and never showed the only right one."""
    text = "kill -9 ollama, exit code -1, signal -71 dBm, offset -1.5 volts, tail -100 log"
    with _corpus() as conn:
        right = _item(conn, text)
        for n in range(8):
            _item(conn, f"{text.replace('-', '')} x{n}")
        assert _leg(conn, query)[0] == right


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


# --- the first pass reads prose as prose --------------------------------------------------


def _relay_corpus(conn: psycopg.Connection) -> int:
    """One answer among many texts that share a word with the question."""
    answer = _item(conn, "restart the tunnel when the relay hangs")
    for n in range(12):
        _item(conn, f"not here, and not there {n}")
        _item(conn, f"the tunnel is long {n}")
    for n in range(40):
        _item(conn, f"filler{n}")
    return answer


def test_or_in_a_sentence_does_not_fill_the_leg_with_one_half_of_it():
    """Read as OR it meant (restart & the & tunnel) | not: every text with "not" in it. Those
    were enough hits to skip the second search, which would have ranked the answer first."""
    with _corpus() as conn:
        answer = _relay_corpus(conn)
        found = _leg(conn, "restart the tunnel or not")
    assert found[0] == answer
    assert len(found) == 13, "the answer and the texts about the tunnel, none about 'not'"


@pytest.mark.parametrize(
    "query", ["curl -K", "curl (-K)", "curl - K", "- curl\n- K", "curl <-K", "curl<->K"]
)
def test_a_dash_does_not_exclude_the_word_behind_it(query):
    """A flag, a pause, a list, an arrow: read as NOT, each left out just the answer."""
    with _corpus() as conn:
        answer = _item(conn, "curl -K reads its settings from a file")
        for n in range(6):
            _item(conn, f"curl fetches page {n}")
            _item(conn, f"filler{n}")
        assert _leg(conn, query)[0] == answer


def test_an_upper_case_or_and_quotes_still_make_a_search_expression():
    with _corpus() as conn:
        tunnel = _item(conn, "restart the tunnel")
        bridge = _item(conn, "restart the bridge")
        cold = _item(conn, "a cold start of the bridge")
        for n in range(20):
            _item(conn, f"filler{n}")
        either = search_words.strict_query("tunnel OR bridge")
        without = search_words.strict_query('"the bridge" -cold')
        found = [
            {
                r[0]
                for r in conn.execute(
                    "SELECT item_id FROM chunks WHERE tsv @@ websearch_to_tsquery('simple', %s)",
                    (query,),
                ).fetchall()
            }
            for query in (either, without)
        ]
    assert found == [{tunnel, bridge, cold}, {bridge}]


@pytest.mark.parametrize(
    ("query", "read_as"),
    [
        ("restart it or not", 'restart it "or" not'),
        ("Relay Or tunnel, or, both", 'Relay "Or" tunnel, "or", both'),
        ("-or", '"or"'),
        ("either/or, or-else and or_x of the floor", None),
        ("kb-session-flush on 2026-12-17 at bms_adc_sweep", None),
        ("-71 dBm at 2026-12-17, (-4.5) V or x-3", '"-71" dBm at 2026-12-17, ("-4.5") V "or" x-3'),
        ("-71 dBm - or less", '"-71" dBm  "or" less'),
        ("-71 dBm OR -cold", '"-71" dBm OR -cold'),
        ("-20ms, -2026-12-17 and -3d-printer", '"-20ms," 2026-12-17 and 3d-printer'),
        ('"dump" -2026-12-17, (-3d-printer)', '"dump" 2026-12-17, (3d-printer)'),
        ('"a -1" -1 "b', '"a -1" "-1" "b'),
        ('"or not" -cold or warm', None),
        ('export -csv "a -b" --flag -"c d" -(e) 1-2 a->b', None),
        ('"the relay" - it hangs', '"the relay"   it hangs'),
        ('"a" - -K, - --flag', '"a"  K,  flag'),
        ('"a" |-| b', '"a" | | b'),
        ("floor ORDER or ORACLE", 'floor ORDER "or" ORACLE'),
        ("wait <-ctx.Done, relay<->tunnel", "wait <ctx.Done, relay<>tunnel"),
        ("less <or equal -> more", 'less <"or" equal > more'),
    ],
)
def test_only_the_two_operators_are_taken_out_of_a_query(query, read_as):
    """None: the text stays exactly as it is. So a name or a date of several parts is still one
    phrase, and a query without "or" and without a dash is searched as before."""
    assert search_words.strict_query(query) == (read_as or query)


def test_no_mix_of_or_and_dashes_reaches_postgres_as_an_operator():
    """The rules above are read off the parser of Postgres; this asks the parser itself."""
    pieces = [
        *("or", "Or", "or,", "or-", "or_", "(or", "or)", "'or'", "-or", "x-", "a|b", "!x", "&"),
        *("<", "<-", "<->", "<--", "->", "<or", "a<-b"),
        *(
            "-",
            "--",
            "---",
            "-x",
            "--x",
            "(-x)",
            "-(x)",
            "-71",
            "-4.5",
            "2026-12-17",
            "a-b",
            "relay",
        ),
    ]
    rng = random.Random(4)
    gaps = [" ", " ", " ", "\n", "\t", "", "  ", "\u00a0", "\u2003"]
    queries = [
        "".join(rng.choice(pieces) + rng.choice(gaps) for _ in range(rng.randint(2, 9)))
        for _ in range(3000)
    ]
    with _corpus() as conn:
        rows = conn.execute(
            "SELECT q, websearch_to_tsquery('simple', strict)::text, "
            "websearch_to_tsquery('simple', q)::text "
            "FROM unnest(%s::text[], %s::text[]) AS t(q, strict)",
            (queries, [search_words.strict_query(q) for q in queries]),
        ).fetchall()
    assert sum("|" in raw or "!" in raw for _q, _strict, raw in rows) > 1000, "the premise"
    assert [(q, strict) for q, strict, _raw in rows if "|" in strict or "!" in strict] == []


_LINE = "-" * 70


@pytest.mark.parametrize(
    "query",
    [
        f'"gearbox" relay {"-" * 32}',
        f'"gearbox" {_LINE} relay',
        f"gearbox OR relay {_LINE}",
        f'{_LINE}"gearbox" relay',
        '"gearbox" | relay | cold | |-----------|-----------|-----------|-----------| | a |',
        '"gearbox" relay ' + "|-" * 40 + "|",
        '"gearbox" relay ' + "- " * 40,
        '"gearbox" ' + "-(" * 40 + "relay",
    ],
)
def test_a_ruler_or_a_table_in_a_search_is_no_error(query):
    """Postgres read every dash as a NOT and gave up at 32 of them. The search answered 500, and
    the prompt hook then left all sessions of that machine without notes for five minutes."""
    with _corpus() as conn:
        answer = _item(conn, "the gearbox stalls when the relay is cold")
        assert _leg(conn, query) == [answer]


def test_no_search_expression_ends_in_an_error():
    """Quotes, operators and dashes in any order, and long runs of them."""
    pieces = ["-", "--", "---", "|", "(", ")", "<", "&", "!", "-(", "|-", "-x", "--x", "-9", "-1.5"]
    pieces += ['"', '"a b"', '-"a b"', "OR", "or", "relay", "2026-12-17", "\n"]
    rng = random.Random(5)
    queries = [
        '"relay" '
        + "".join(
            rng.choice(pieces) * rng.choice([1, 1, 1, 40]) + rng.choice(["", " "])
            for _ in range(rng.randint(2, 9))
        )
        for _ in range(3000)
    ]
    with _corpus() as conn:
        rows = conn.execute(
            "SELECT websearch_to_tsquery('simple', q)::text FROM unnest(%s::text[]) AS q",
            ([search_words.strict_query(q) for q in queries],),
        ).fetchall()
    assert len(rows) == len(queries)
    assert sum("!" in parsed for (parsed,) in rows) > 500, "a dash before a word is still a NOT"


def test_a_pasted_table_gets_an_answer_over_rest(kb, monkeypatch):
    from starlette.testclient import TestClient

    from kbcore.config import settings
    from kbcore.ingest import ingest
    from kbrest.server import build_app

    token = "kbtest-" + "0" * 32
    monkeypatch.setattr(settings, "kb_token", token)
    item = ingest("p", "note", "Gearbox stall", "The gearbox stalls when the relay is cold.")
    table = 'why "gearbox" | relay | cold | |-----------|-----------|-----------|-----------|'
    answer = TestClient(build_app(), raise_server_exceptions=False).get(
        "/api/search",
        params={"q": table, "k": 3},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert answer.status_code == 200, answer.text
    assert [hit["item_id"] for hit in answer.json()] == [item]
