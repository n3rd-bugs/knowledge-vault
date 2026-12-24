r"""kbcore.search_legs — candidate-generation legs for hybrid search (PLAN.md §5.4).

Split out of search.py to keep that module lean (CLAUDE.md: files < ~300 lines),
mirroring the search_expand split. Three legs, each walled by the SAME
scope/status/valid-time WHERE fragment the caller (kbcore.search) builds:

- vector leg: cosine over current-model chunks, with the HNSW candidate window
  widened for the leg's transaction so the post-scan status/scope wall cannot
  starve it (see ``_tune_vector_scan``);
- keyword leg: ``websearch_to_tsquery('simple', q)`` — 'simple' keeps Urdu and
  identifiers like ENC4417 un-stemmed (DATA-6/V7). AND semantics first; when
  AND yields fewer than KW_OR_FALLBACK_MIN rows on a multi-word query, rerun as
  an OR over the query's PARSED lexemes (so file/host tokens like
  ``psycopg.errors.undefinedcolumn`` still match) — one non-matching token no
  longer kills the whole leg. OR rows, ONE PER ITEM (its best chunk), are ordered
  by IDF-weighted lexeme coverage, then ts_rank_cd — an item stuffed with one common
  term cannot outrank a broad match — and an item matching a single lexeme is admitted
  only when that lexeme is rare. AND matches keep their ranks ahead of OR-only matches;
- identifier leg: word-boundary (``\m..\M``) match of the query's identifier
  tokens over item titles + chunks, ranked by distinct-token match count then
  recency. Runs only for identifier-DOMINANT queries (at least half the words
  are identifiers — bare symbols, part numbers), so prose queries are not
  flooded by recency-ranked acronym mentions. When the full symbol matches
  nothing, falls back to word-PREFIX matches of its parts (``bms_adc_sweep`` →
  ``\mbms|\madc|\msweep`` reaches BMS3310 ADC-sweep knowledge).

Legs are fused with RRF (Σ 1/(RRF_K + rank)), collapsed to items (best chunk
wins). Bonuses/boosts are applied by the caller AFTER graph expansion.
"""

from __future__ import annotations

import json
import re
from typing import Any

from kbcore import embed as embed_mod
from kbcore import search_words
from kbcore.config import settings

RRF_K = 60
CANDIDATES = 40
# OR-fallback threshold: with >= this many AND-matching chunk rows the strict
# leg has enough signal; below it, the query likely carries a poison token
# (AND semantics: one non-matching term kills every row) so the OR rerun fires.
KW_OR_FALLBACK_MIN = 5
# Cap identifier tokens used by the identifier leg and the exact-id bonus: each
# is a word-regex lookup of its own, and in the bonus one read of every candidate's texts, so an
# unbounded token count (a 500-token pasted query) would amplify (review finding).
MAX_ID_TOKENS = 8
# Cap on the lexemes the OR fallback searches: its cost grows with every row they
# match. 64 took 18.8s for a brief seeded with git commit SUBJECTS (~30 lexemes),
# past the hook's 20s budget, so the brief silently returned nothing (KB 1111).
# 12 is well above what carries signal, PROVIDED they are the rarest ones: a longer
# query is ranked by search_words, and the count below keeps the 12 rarest.
MAX_OR_LEXEMES = 12
# Fallback HNSW candidate window when pgvector is too old for iterative scans
# (< 0.8). Must stay comfortably ABOVE CANDIDATES — that headroom IS the fix
# (see _tune_vector_scan); the tripwire test asserts the relationship so raising
# CANDIDATES cannot silently re-open the hole.
VECTOR_EF_SEARCH_FALLBACK = 120

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _is_identifier(t: str) -> bool:
    """True for real code identifiers, not ordinary capitalized words.

    Qualifies: a digit or underscore anywhere; an all-caps acronym (len >= 2,
    e.g. GPS, RTC); an internal capital (camelCase/PascalCase, e.g. TickLabel).
    Excludes sentence-initial capitals and single letters (How, Postgres, A, I).
    """
    if any(c.isdigit() for c in t) or "_" in t:
        return True
    if len(t) >= 2 and t.isupper():
        return True
    return any(c.isupper() for c in t[1:])  # capital after the first char


def _identifier_tokens(query: str) -> list[str]:
    """Identifier-like query tokens (deduped, order-preserving)."""
    return list(dict.fromkeys(t for t in _WORD_RE.findall(query) if _is_identifier(t)))


def _id_dominant(query: str, id_tokens: list[str]) -> bool:
    """True when identifiers make up at least HALF the query's words.

    The identifier leg exists for symbol lookups ("bms_adc_sweep",
    "ENC4417 M12") — for prose queries that merely mention an acronym it
    would inject recency-ranked mentions of that acronym as noise.
    """
    words = re.findall(r"\w+", query)
    return bool(id_tokens) and 2 * len(id_tokens) >= len(words)


def _token_parts(token: str) -> list[str]:
    """Alphabetic parts (len >= 3) of an identifier: underscores + camel humps.

    bms_adc_sweep → [bms, adc, sweep]; UndefinedColumn → [Undefined, Column].
    """
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", token.replace("_", " "))
    return re.findall(r"[A-Za-z]{3,}", spaced)


def _hnsw_capabilities(conn) -> tuple[bool, bool]:
    """(iterative_scan available, ef_search available) for THIS connection.

    pgvector registers its GUCs when its shared library is loaded, and that
    happens on the first call INTO the library — not at connect. So a probe on a
    fresh connection reports "unavailable" for both unless something has already
    touched a vector value. The cheap `'[0]'::vector` cast below forces the load
    (it calls vector_in), after which `current_setting(..., missing_ok)` answers
    truthfully and, crucially, never raises — so this probe can never poison the
    caller's transaction the way a bare `SET` of an unknown GUC would.
    """
    conn.execute("SELECT '[0]'::vector")
    row = conn.execute(
        "SELECT current_setting('hnsw.iterative_scan', true) IS NOT NULL,"
        "       current_setting('hnsw.ef_search', true) IS NOT NULL"
    ).fetchone()
    return bool(row[0]), bool(row[1])


def _tune_vector_scan(conn) -> str:
    """Widen the HNSW candidate window for the vector leg's transaction.

    THE BUG THIS FIXES. pgvector's default ``hnsw.ef_search`` is 40 — exactly
    this leg's LIMIT — and the status/scope wall lives on ``items``, so it is
    applied AFTER the index scan, not inside it. The scan hands the executor its
    40 nearest chunks and reports end-of-scan; every non-active one among them
    is then dropped and the leg returns FEWER than CANDIDATES rows. Supersession
    mints non-active near-duplicates permanently by design (Inv. 5), so this
    deepens with corpus age: live probes returned as few as 24 of 40 candidates
    (median 38) and the nightly golden eval's hit@5 fell 0.91 -> 0.88.

    ``hnsw.iterative_scan`` (pgvector >= 0.8) is the real fix: asked for more
    tuples than the first window yielded, the scan RESUMES with a wider search
    instead of reporting end-of-scan, so a post-scan filter can no longer
    truncate the window; cost stays bounded by ``hnsw.max_scan_tuples``.
    ``strict_order``, never ``relaxed_order``: RRF fusion derives each
    candidate's rank from its ROW POSITION (``enumerate`` in _rrf_fuse), and
    relaxed_order may emit tuples out of distance order — it would silently
    scramble the ranks the fusion arithmetic is built on.

    Older pgvector has no iterative scan, so there we only buy headroom
    (ef_search = VECTOR_EF_SEARCH_FALLBACK, 3x the LIMIT). A FIXED window can
    always be starved by a deep enough filter, which is why iterative_scan is
    detected and PREFERRED rather than assumed absent.

    ``set_config(..., is_local => true)`` is SET LOCAL, so the tuning dies with
    the leg's transaction and cannot leak onto a reused connection; an
    autocommit connection has no transaction to be local to, so it falls back to
    session scope. Returns what was applied, for tests and logging.
    """
    iterative, ef_search = _hnsw_capabilities(conn)
    is_local = not getattr(conn, "autocommit", False)
    if iterative:
        conn.execute("SELECT set_config('hnsw.iterative_scan', 'strict_order', %s)", (is_local,))
        return "iterative_scan=strict_order"
    if ef_search:
        conn.execute(
            "SELECT set_config('hnsw.ef_search', %s, %s)",
            (str(VECTOR_EF_SEARCH_FALLBACK), is_local),
        )
        return f"ef_search={VECTOR_EF_SEARCH_FALLBACK}"
    return "none"


def _vector_leg(
    conn, query: str, where: str, params: list[Any], *, patient: bool = False
) -> list[tuple[int, str]]:
    # Widen the HNSW candidate window BEFORE the scan: the WHERE wall below is
    # applied after it, so a default-width window returns short (_tune_vector_scan).
    _tune_vector_scan(conn)
    # embed_query, not embed_one: the QUERY side carries the instruction prefix
    # required by instruction-aware embedders (asymmetric contract, embed.py).
    qvec = json.dumps(embed_mod.embed_query(query, patient=patient), separators=(",", ":"))
    rows = conn.execute(
        f"""
        SELECT c.item_id, c.text
        FROM chunks c
        JOIN items i ON i.id = c.item_id
        LEFT JOIN projects p ON p.name = i.project
        WHERE c.embed_model = %s AND c.embedding IS NOT NULL AND {where}
        ORDER BY c.embedding <=> %s::vector
        LIMIT {CANDIDATES}
        """,
        [settings.kb_embed_model, *params, qvec],
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def _keyword_leg(conn, query: str, where: str, params: list[Any]) -> list[tuple[int, str]]:
    """AND tsquery, with an OR fallback when AND yields < KW_OR_FALLBACK_MIN rows.

    The AND pass reads prose as prose (search_words.strict_query). The fallback ORs the
    query's parsed lexemes (still parameterized — never interpolated), same
    WHERE wall, same CANDIDATES cap, ordered by IDF-weighted item coverage then
    ts_rank_cd; a single-lexeme item is admitted only for a rare lexeme. Single-word
    queries never fall back (their OR is the AND query again; a lone symbol
    like bms_adc_sweep is the identifier leg's job, not a bms|adc|sweep soup).
    """
    rows = conn.execute(
        f"""
        SELECT c.item_id, c.text
        FROM chunks c
        JOIN items i ON i.id = c.item_id
        LEFT JOIN projects p ON p.name = i.project,
        websearch_to_tsquery('simple', %s) q
        WHERE c.tsv @@ q AND {where}
        ORDER BY ts_rank_cd(c.tsv, q) DESC
        LIMIT {CANDIDATES}
        """,
        [search_words.strict_query(query), *params],
    ).fetchall()
    rows = [(r[0], r[1]) for r in rows]
    if len(rows) >= KW_OR_FALLBACK_MIN or len(query.split()) < 2:
        return rows
    lexemes = [
        r[0]
        for r in conn.execute(
            "SELECT unnest(tsvector_to_array(to_tsvector('simple', %s)))", (query,)
        ).fetchall()
    ]
    if len(lexemes) < 2:
        return rows
    lexemes = search_words.or_candidates(conn, lexemes, MAX_OR_LEXEMES)
    or_rows = _or_coverage_rows(conn, lexemes, where, params)
    and_items = {item_id for item_id, _text in rows}
    merged = rows + [(i, t) for i, t in or_rows if i not in and_items]
    return merged[:CANDIDATES]


def _or_coverage_rows(
    conn, lexemes: list[str], where: str, params: list[Any]
) -> list[tuple[int, str]]:
    """OR-matched ITEMS, each by its best chunk, ordered by IDF-WEIGHTED lexeme coverage.

    Each lexeme carries weight ln(1 + N_items/df); an item's key is the sum over
    its DISTINCT matched lexemes, so one rare topic anchor ("drift",
    "antenna") outweighs several ubiquitous words ("time", "start") — a doc
    stuffed with common terms cannot bury the on-topic hit. Items matching a
    single lexeme are admitted only when that lexeme is RARE (df at most
    max(8, N/100)): the one term that matters, unstemmed variants and all.

    ONE ROW PER ITEM (E3, eval/EPOCHS.md). The key is an item's, so a long document's
    chunks all sort together: under a LIMIT on chunk rows the first few documents filled
    the leg (a median of 4 items in 40 rows on real queries), and a short item holding the
    answer never reached fusion. An item's row is its best chunk over the KEPT lexemes:
    ranked over all of them it was the chunk with the most stopwords, and that chunk is
    what fusion's snippet and the reranker read for an item only this leg found.
    ``sum(w ORDER BY w)``: float addition depends on order, and under a hash plan items
    with equal weights differed by an ulp, which outranked every tie rule below it.

    READ ONCE. What costs here is fetching the rows that hold a word, so each word's rows are
    fetched one time: an item keeps its words as the bits of one number, and the counts, the
    weights and the coverage all come from there (at most 36 words: search_words.or_candidates).
    Only the items that can still reach the first CANDIDATES are ranked by text.
    """
    return conn.execute(
        f"""
        WITH tok AS MATERIALIZED (
            SELECT tq, ord, (dense_rank() OVER (ORDER BY tq::text) - 1)::int AS bit
            FROM unnest(%s::text[]) WITH ORDINALITY AS u(t, ord),
                 LATERAL (SELECT {search_words.LEXEME_QUERY} AS tq) AS q
        ),
        stats AS MATERIALIZED (SELECT count(*)::float AS n_items FROM items),
        found AS MATERIALIZED (
            SELECT c.item_id, bit_or(1::bigint << t.bit) AS words
            FROM (SELECT DISTINCT ON (bit) bit, tq FROM tok) t JOIN chunks c ON c.tsv @@ t.tq
            GROUP BY c.item_id
        ),
        -- few combinations of words for many items, so what follows is counted on them
        combo AS MATERIALIZED (SELECT words, count(*) AS items FROM found GROUP BY words),
        counted AS (
            SELECT tq, ord, bit, (SELECT COALESCE(sum(items), 0)::bigint FROM combo
                                   WHERE (words >> tok.bit) & 1 = 1) AS df
            FROM tok
        ),
        -- DROP THE STOPWORDS. The 'simple' config keeps them (deliberately —
        -- it also keeps Urdu and identifiers), so a natural-language prompt like
        -- "how does the retry backoff work in this service" carries lexemes that
        -- match nearly EVERY chunk. Their IDF weight ln(1 + N/df) tends to zero,
        -- so they cannot change the ranking, but ranking by text would have to read
        -- every row they match: measured 22.9s versus 0.8s for the same query
        -- with stopwords removed by hand. Filtering by df is language-agnostic —
        -- it needs no stopword list and adapts to whatever this corpus finds
        -- common. Keep the rarest few if EVERY lexeme is common, so a query made
        -- entirely of frequent words still returns something.
        -- When there are more words than places, one that occurs nowhere (a typo,
        -- an unknown name) must not take a place; ties keep the caller's order.
        sel AS (
            SELECT tq, bit, df FROM counted
             WHERE df <= GREATEST(8, ((SELECT n_items FROM stats) / 3)::bigint)
                   AND (df > 0 OR NOT %s)
             ORDER BY df, ord
             LIMIT %s
        ),
        selected AS (
            SELECT * FROM sel
            UNION ALL
            SELECT tq, bit, df FROM (
                SELECT tq, bit, df FROM counted ORDER BY df = 0, df, ord LIMIT 3
            ) fallback
            WHERE NOT EXISTS (SELECT 1 FROM sel)
        ),
        worth AS MATERIALIZED (
            SELECT combo.words, count(*) AS n, sum(w ORDER BY w) AS wsum, min(df) AS min_df
            FROM combo JOIN (
                SELECT DISTINCT bit, df,
                       ln(1.0 + (SELECT n_items FROM stats) / GREATEST(df, 1)) AS w
                FROM selected
            ) s ON (combo.words >> s.bit) & 1 = 1
            GROUP BY combo.words
        ),
        short AS MATERIALIZED (
            SELECT found.item_id, worth.wsum
            FROM found JOIN worth ON worth.words = found.words
            JOIN items i ON i.id = found.item_id
            LEFT JOIN projects p ON p.name = i.project
            WHERE {where}
                  AND (worth.n >= 2
                       OR worth.min_df <= GREATEST(8, (SELECT n_items FROM stats) / 100))
            ORDER BY worth.wsum DESC
            FETCH FIRST {CANDIDATES} ROWS WITH TIES
        ),
        kept AS (
            SELECT string_agg(tq::text, ' | ') FILTER (WHERE numnode(tq) > 0)::tsquery AS q
            FROM selected
        ),
        best AS (
            SELECT DISTINCT ON (c.item_id) c.item_id, c.id AS chunk_id, short.wsum,
                   ts_rank_cd(c.tsv, kept.q) AS r
            FROM short JOIN chunks c ON c.item_id = short.item_id
            CROSS JOIN kept
            WHERE c.tsv @@ kept.q
            ORDER BY c.item_id, r DESC, c.ord
        ),
        top AS (
            SELECT * FROM best ORDER BY wsum DESC, r DESC, item_id DESC LIMIT {CANDIDATES}
        )
        SELECT top.item_id, c.text
        FROM top JOIN chunks c ON c.id = top.chunk_id
        ORDER BY top.wsum DESC, top.r DESC, top.item_id DESC
        """,
        [lexemes, len(lexemes) > MAX_OR_LEXEMES, MAX_OR_LEXEMES, *params],
    ).fetchall()


def _identifier_leg(
    conn, tokens: list[str], where: str, params: list[Any]
) -> list[tuple[int, str]]:
    """Word-boundary identifier matches over titles+chunks under the same wall.

    Ranked by how many DISTINCT query identifiers an item matches, then recency.
    Tokens come from _identifier_tokens ([A-Za-z0-9_] only), so embedding them
    in a ``\\m..\\M`` pattern needs no regex escaping; the patterns themselves
    still travel as one parameterized text[] — never interpolated into SQL.
    When no item matches any FULL token, retries with word-PREFIX patterns of
    the tokens' parts (``\\mbms`` reaches BMS3310 for query bms_adc_sweep).
    """
    tokens = tokens[:MAX_ID_TOKENS]
    if not tokens:
        return []
    rows = _id_match_rows(conn, [rf"\m{t}\M" for t in tokens], where, params, min_matches=1)
    if rows:
        return rows
    parts = list(dict.fromkeys(p for t in tokens for p in _token_parts(t)))[:MAX_ID_TOKENS]
    if not parts or set(p.lower() for p in parts) == set(t.lower() for t in tokens):
        return rows
    # High-precision fallback: EVERY part must appear ("mentions a BMS part AND
    # adc AND sweep") — any-part matches would flood the leg with items that
    # merely contain one common word and double-count against the vector leg.
    return _id_match_rows(conn, [rf"\m{p}" for p in parts], where, params, min_matches=len(parts))


# Where the symbol search finds its names. The trigram indexes of migration 026 answer
# ``column ~* pattern``, but only for three letters or digits in a row, or nearly so.
_NAMES_BY_INDEX = """
        hit AS (
            SELECT c.item_id, pt.ord FROM pt JOIN chunks c ON c.text ~* pt.pat
            UNION
            SELECT i.id, pt.ord FROM pt JOIN items i ON i.title ~* pt.pat
        )"""
# For S3 or a_b the index hands over every row, twice the work of reading the table. So a search
# with such a name reads it once, for all its names together; ``|| ''`` keeps the index out. The
# filter is applied here already: the texts of a small project are found through its items.
_NAMES_IN_ONE_PASS = """
        seen AS MATERIALIZED (
            SELECT c.item_id, c.text FROM chunks c JOIN items i ON i.id = c.item_id
            LEFT JOIN projects p ON p.name = i.project
            WHERE {where} AND (c.text || '') ~* %s
            UNION ALL
            SELECT i.id, i.title FROM items i LEFT JOIN projects p ON p.name = i.project
            WHERE {where} AND (i.title || '') ~* %s
        ),
        hit AS (
            SELECT DISTINCT seen.item_id, pt.ord FROM seen JOIN pt ON seen.text ~* pt.pat
        )"""


def _id_match_rows(
    conn, patterns: list[str], where: str, params: list[Any], min_matches: int
) -> list[tuple[int, str]]:
    """Items whose title or text matches at least ``min_matches`` of the patterns, most first,
    then the newest. By the index it starts at the texts, not at the items (migration 026)."""
    hit, once = _NAMES_BY_INDEX, []
    if min(len(re.sub(r"\\[mM]|_", "", pattern)) for pattern in patterns) < 3:
        hit, once = _NAMES_IN_ONE_PASS.format(where=where), [*params, "|".join(patterns)] * 2
    rows = conn.execute(
        f"""
        WITH pt AS (SELECT pat, ord FROM unnest(%s::text[]) WITH ORDINALITY AS u(pat, ord)),
        {hit},
        matched AS (
            SELECT i.id AS item_id, i.created_at, count(*) AS n_tokens
            FROM hit JOIN items i ON i.id = hit.item_id
            LEFT JOIN projects p ON p.name = i.project
            WHERE {where}
            GROUP BY i.id
            HAVING count(*) >= %s
            ORDER BY n_tokens DESC, i.created_at DESC, i.id DESC
            LIMIT {CANDIDATES}
        )
        SELECT m.item_id,
               COALESCE((SELECT c.text FROM chunks c JOIN pt ON c.text ~* pt.pat
                         WHERE c.item_id = m.item_id ORDER BY c.ord LIMIT 1), '')
        FROM matched m
        ORDER BY m.n_tokens DESC, m.created_at DESC, m.item_id DESC
        """,
        [patterns, *once, *params, min_matches],
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def _rrf_fuse(*legs: list[tuple[int, str]]) -> list[tuple[int, float, str]]:
    """RAW RRF over N legs, collapsed to items (best/earliest chunk is snippet).

    No bonuses here: boost_project / exact-identifier are applied by the caller
    AFTER graph expansion (search_expand seeds off these RAW scores). An empty
    leg contributes nothing, so 2-leg callers fuse exactly as before.
    """
    scores: dict[int, float] = {}
    snippets: dict[int, str] = {}
    for leg in legs:
        seen: set[int] = set()
        for rank, (item_id, text) in enumerate(leg, start=1):
            if item_id in seen:
                continue  # best chunk per item per leg
            seen.add(item_id)
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (RRF_K + rank)
            if text:
                snippets.setdefault(item_id, text)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    return [(item_id, score, snippets.get(item_id, "")) for item_id, score in ranked]
