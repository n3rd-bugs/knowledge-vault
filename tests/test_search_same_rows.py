"""The two rewritten searches (kbcore.search_legs) against the queries they replace.

Until 2026-12 the word search fetched each word's rows twice, and the symbol search read every
text. Both old queries are kept here, as the reference: the new ones may only save time, never
change a row, a text or the order.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from kbcore import db, search_legs
from kbcore.search import _filters
from kbcore.search_legs import CANDIDATES, MAX_OR_LEXEMES
from kbcore.search_words import LEXEME_QUERY

pytestmark = pytest.mark.usefixtures("kb")

WORDS_BEFORE = """
WITH tok AS (
    SELECT tq, ord,
           (SELECT count(DISTINCT c.item_id) FROM chunks c WHERE c.tsv @@ tq) AS df
    FROM unnest(%s::text[]) WITH ORDINALITY AS u(t, ord),
         LATERAL (SELECT {lexeme_query} AS tq) AS q
),
stats AS (SELECT count(*)::float AS n_items FROM items),
sel AS (
    SELECT tq, df FROM tok
     WHERE df <= GREATEST(8, ((SELECT n_items FROM stats) / 3)::bigint)
           AND (df > 0 OR NOT %s)
     ORDER BY df, ord
     LIMIT %s
),
selected AS (
    SELECT * FROM sel
    UNION ALL
    SELECT tq, df FROM (
        SELECT tq, df FROM tok ORDER BY df = 0, df, ord LIMIT 3
    ) fallback
    WHERE NOT EXISTS (SELECT 1 FROM sel)
),
cov AS (
    SELECT item_id, count(*) AS n, sum(w ORDER BY w) AS wsum, min(df) AS min_df
    FROM (
        SELECT DISTINCT c.item_id, t.tq::text AS lex, t.df,
               ln(1.0 + (SELECT n_items FROM stats) / GREATEST(t.df, 1)) AS w
        FROM chunks c JOIN selected t ON c.tsv @@ t.tq
    ) m
    GROUP BY item_id
),
kept AS (
    SELECT string_agg(tq::text, ' | ') FILTER (WHERE numnode(tq) > 0)::tsquery AS q
    FROM selected
),
best AS (
    SELECT DISTINCT ON (c.item_id) c.item_id, c.id AS chunk_id, cov.wsum,
           ts_rank_cd(c.tsv, kept.q) AS r
    FROM chunks c
    JOIN cov ON cov.item_id = c.item_id
    JOIN items i ON i.id = c.item_id
    LEFT JOIN projects p ON p.name = i.project
    CROSS JOIN kept
    WHERE c.tsv @@ kept.q AND {where}
          AND (cov.n >= 2
               OR cov.min_df <= GREATEST(8, (SELECT n_items FROM stats) / 100))
    ORDER BY c.item_id, r DESC, c.ord
),
top AS (
    SELECT * FROM best ORDER BY wsum DESC, r DESC, item_id DESC LIMIT {candidates}
)
SELECT top.item_id, c.text
FROM top JOIN chunks c ON c.id = top.chunk_id
ORDER BY top.wsum DESC, top.r DESC, top.item_id DESC
"""

SYMBOLS_BEFORE = """
WITH pt AS (SELECT unnest(%s::text[]) AS pat),
matched AS (
    SELECT i.id AS item_id, i.created_at,
           (SELECT count(*) FROM pt WHERE i.title ~* pt.pat OR EXISTS (
                SELECT 1 FROM chunks c
                WHERE c.item_id = i.id AND c.text ~* pt.pat)) AS n_tokens
    FROM items i
    LEFT JOIN projects p ON p.name = i.project
    WHERE {where} AND EXISTS (
        SELECT 1 FROM pt WHERE i.title ~* pt.pat OR EXISTS (
            SELECT 1 FROM chunks c WHERE c.item_id = i.id AND c.text ~* pt.pat))
)
SELECT m.item_id,
       COALESCE((SELECT c.text FROM chunks c JOIN pt ON c.text ~* pt.pat
                 WHERE c.item_id = m.item_id ORDER BY c.ord LIMIT 1), '')
FROM matched m
WHERE m.n_tokens >= %s
ORDER BY m.n_tokens DESC, m.created_at DESC, m.item_id DESC
LIMIT {candidates}
"""

PLAIN = [f"q{name}" for name in "alpha bravo carol delta echo fox golf hotel india jules".split()]
SYMBOLS = ["bms_adc_sweep", "ENC4417", "Enc4417", "RTC", "S3", "x9", "kbRest", "tick_label", "a_b"]
ODD = ["2026-12-17", "-71", "دروازہ", "src/bms/adc_sweep.c", "3.14", "a-b"]
COMMON = ["the", "of", "is"]
NOWHERE = ["qnowhere", "zz_missing_9", "!!", "-4"]
RARE = {f"qedge{n}": n for n in (7, 8, 9, 10)}  # a word alone counts in up to 8 items, not in 9
DAY = datetime(2026, 12, 1, tzinfo=UTC)


def _corpus(rng: random.Random, items: int = 250) -> None:
    """Items of one to six chunks in three projects, one of them without a row of its own; every
    status, few different ages (ties), and words from everywhere to nearly nowhere."""
    edges = [word for word, places in RARE.items() for _ in range(places)]
    vocabulary = PLAIN + SYMBOLS + ODD
    weights = [1 / (n + 1) for n in range(len(vocabulary))]
    rng.shuffle(vocabulary)
    with db.transaction() as conn:
        for project in ("one", "two"):
            conn.execute("INSERT INTO projects (name, domain) VALUES (%s, 'web')", (project,))
        for n in range(items):
            item_id = conn.execute(
                "INSERT INTO items (project, type, title, body, status, created_at) "
                "VALUES (%s, 'note', %s, 'body', %s, %s) RETURNING id",
                (
                    rng.choice(["one", "two", "without-a-row"]),
                    " ".join(rng.choices(vocabulary, weights, k=2)),
                    rng.choice(["active", "active", "active", "superseded", "duplicate"]),
                    DAY + timedelta(days=rng.randrange(5)),
                ),
            ).fetchone()[0]
            for ord_ in range(rng.choice([1, 1, 2, 6])):
                words = rng.choices(vocabulary, weights, k=rng.randrange(1, 9))
                words += [w for w in COMMON if rng.random() < 0.7] + [f"nr{n}"]
                if ord_ == 0 and n < len(edges):
                    words.append(edges[n])
                rng.shuffle(words)
                conn.execute(
                    "INSERT INTO chunks (item_id, ord, text, text_hash) VALUES (%s, %s, %s, %s)",
                    (item_id, ord_, " ".join(words), f"hash-{n}-{ord_}"),
                )
        conn.execute("ANALYZE chunks")


def _walls(rng: random.Random) -> tuple[str, list]:
    return rng.choice(
        [
            ("TRUE", []),
            _filters(None, None, None, None, ["active"], None),
            _filters("one", None, None, None, ["active", "duplicate"], None),
            _filters(None, "web", None, None, ["active"], None),
        ]
    )


def _lexemes(conn, words: list[str]) -> list[str]:
    sql = "SELECT unnest(tsvector_to_array(to_tsvector('simple', %s)))"
    return [r[0] for r in conn.execute(sql, (" ".join(words),)).fetchall()]


@pytest.mark.parametrize("seed", range(4))
def test_the_word_search_gives_the_rows_of_the_query_it_replaces(seed):
    rng = random.Random(seed)
    _corpus(rng)
    everything = PLAIN + SYMBOLS + ODD + COMMON + NOWHERE + 2 * list(RARE)
    full, empty = 0, 0
    with db.connect() as conn:
        for _ in range(80):
            most = rng.choice([4, len(everything)])
            words = _lexemes(conn, rng.sample(everything, rng.randrange(1, most)))
            words = (words + rng.sample(words, min(2, len(words))))[:36]  # a word may come twice
            rng.shuffle(words)
            where, params = _walls(rng)
            before = WORDS_BEFORE.format(
                lexeme_query=LEXEME_QUERY, where=where, candidates=CANDIDATES
            )
            wanted = conn.execute(
                before, [words, len(words) > MAX_OR_LEXEMES, MAX_OR_LEXEMES, *params]
            ).fetchall()
            assert search_legs._or_coverage_rows(conn, words, where, params) == wanted, words
            full += len(wanted) == CANDIDATES
            empty += not wanted
    assert full >= 5 and empty < 40, "the cases cut at the limit are the ones that can go wrong"


@pytest.mark.parametrize("by_index", [False, True])
@pytest.mark.parametrize("seed", range(3))
def test_the_symbol_search_gives_the_rows_of_the_query_it_replaces(seed, by_index):
    rng = random.Random(seed)
    _corpus(rng)
    found = 0
    with db.connect() as conn:
        if by_index:
            conn.execute("SET LOCAL enable_seqscan = off")
        for _ in range(40):
            if rng.random() < 0.7:
                known = SYMBOLS if rng.random() < 0.5 else [n for n in SYMBOLS if len(n) > 3]
                names = rng.sample(known + PLAIN + ["zz_missing_9"], rng.randrange(1, 6))
                patterns, least = [rf"\m{name}\M" for name in names], 1
            else:
                parts = rng.sample(["bms", "adc", "sweep", "Enc", "tick", "qal"], 2)
                patterns, least = [rf"\m{part}" for part in parts], len(parts)
            where, params = _walls(rng)
            before = SYMBOLS_BEFORE.format(where=where, candidates=CANDIDATES)
            wanted = conn.execute(before, [patterns, *params, least]).fetchall()
            rows = search_legs._id_match_rows(conn, patterns, where, params, least)
            assert rows == wanted, patterns
            found += bool(wanted)
    assert found >= 20


class _Recording:
    """A connection that keeps the statement it runs."""

    def __init__(self, conn):
        self.conn, self.statement = conn, None

    def execute(self, sql, params=None):
        self.statement = (sql, params)
        return self.conn.execute(sql, params)


def _plan(names: list[str], where: str, params: list) -> str:
    """How Postgres looks for these names when it reads a whole table only where it has to."""
    with db.connect() as conn:
        conn.execute("SET LOCAL enable_seqscan = off")
        recording = _Recording(conn)
        search_legs._id_match_rows(recording, [rf"\m{n}\M" for n in names], where, params, 1)
        sql, args = recording.statement
        return "\n".join(r[0] for r in conn.execute(f"EXPLAIN {sql}", args).fetchall())


@pytest.mark.parametrize(
    ("names", "by_index"),
    [
        (["bms_adc_sweep"], True),
        (["RTC", "ENC4417"], True),
        (["S3"], False),
        (["a_b"], False),
        (["bms_adc_sweep", "S3"], False),
    ],
)
def test_a_name_is_looked_up_in_the_index_if_the_index_knows_it(names, by_index):
    """Another operator, or an expression around the column, and every text is read again. And for
    a name without three letters the index gives every row, slower than reading the table."""
    _corpus(random.Random(1))
    plan = _plan(names, "TRUE", [])
    assert ("chunks_text_trgm_idx" in plan) is by_index, plan
    assert ("items_title_trgm_idx" in plan) is by_index, plan


def test_a_short_name_in_one_project_does_not_cost_a_pass_over_all_texts():
    """It read every text of the KB and only then asked for the project, so the search of a
    machine that may read one small project took as long as a search over everything."""
    _corpus(random.Random(1))
    with db.transaction() as conn:
        conn.execute("UPDATE items SET project = 'small' WHERE id % 50 = 0")
        conn.execute("ANALYZE items")
    where, params = _filters("small", None, None, None, ["active"], None)
    with db.connect() as conn:
        conn.execute("SET LOCAL enable_seqscan = off")
        recording = _Recording(conn)
        search_legs._id_match_rows(recording, [r"\mS3\M"], where, params, 1)
        sql, args = recording.statement
        ((explained,),) = conn.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", args).fetchall()
        for table in ("chunks", "items"):
            everything = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            assert 0 < _rows_read(explained[0]["Plan"], table) < everything / 4, explained


def _rows_read(plan: dict, table: str) -> int:
    """How many rows of this table a statement looked at."""
    rows = sum(_rows_read(step, table) for step in plan.get("Plans", []))
    if plan.get("Relation Name") == table:
        read = plan["Actual Rows"] + plan.get("Rows Removed by Filter", 0)
        rows += read * plan["Actual Loops"]
    return rows


def test_no_test_schema_holds_the_extension_of_the_live_indexes():
    """The tests drop their schema with CASCADE. An extension in it would take along every index
    that uses it, the live ones too (migration 026 names the schema for that reason)."""
    with db.connect() as conn:
        schema = conn.execute(
            "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
            "WHERE e.extname = 'pg_trgm'"
        ).fetchone()
    assert schema == ("public",)
