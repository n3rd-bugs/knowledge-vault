"""kbcore.search_words — which words of a long query the OR search looks for (PLAN.md §5.4).

The OR fallback (kbcore.search_legs) has 12 places, and most prompts of the session
hooks have more different words than that. Postgres lists a query's lexemes in
alphabetical order, so a plain cut keeps "after, also, and" and drops the word that
matters. This module ranks them by rarity first, from the statistics that ANALYZE keeps
anyway: one small read of the catalog, no scan of ``chunks``. The OR search then counts
the candidates exactly and keeps the rarest that occur at all.
"""

from __future__ import annotations

# How many words outside the statistics become candidates. More than there are places,
# because the statistics cannot tell a rare word from one that occurs nowhere; the exact
# count drops those, and it is quick for both.
MAX_UNLISTED = 24


def _common_words(conn, lexemes: list[str]) -> dict[str, float]:
    """The share of chunks holding each word, for those of ``lexemes`` that Postgres lists
    as common in ``chunks.tsv``. Empty where the table was never analyzed.

    The frequency array ends with a few summary values that belong to no word; unnest
    pairs them with NULL, which the filter drops.
    """
    rows = conn.execute(
        """
        SELECT e.lexeme, e.freq
        FROM pg_stats s
        CROSS JOIN LATERAL unnest(s.most_common_elems::text::text[], s.most_common_elem_freqs)
             AS e(lexeme, freq)
        WHERE s.schemaname = current_schema() AND s.tablename = 'chunks' AND s.attname = 'tsv'
              AND e.lexeme = ANY(%s)
        """,
        (lexemes,),
    ).fetchall()
    return {lexeme: float(freq) for lexeme, freq in rows}


def or_candidates(conn, lexemes: list[str], places: int) -> list[str]:
    """The words of a query worth counting, likely rarest first.

    A query whose words all fit into ``places`` comes back untouched. Otherwise: words
    outside the statistics first, then by rising frequency; among equals the longer word,
    then the alphabet. With no statistics at all, the longest words win.

    The rarest listed words always come along: they do occur, so a pasted log full of
    unknown names cannot leave the search with nothing. ``places`` of them fill every
    place, and the more frequent ones behind them (the costly counts) need no look.
    """
    if len(lexemes) <= places:
        return lexemes
    common = _common_words(conn, lexemes)
    ranked = sorted(lexemes, key=lambda w: (common.get(w, 0.0), -len(w), w))
    unlisted = [w for w in ranked if w not in common]
    listed = [w for w in ranked if w in common]
    return unlisted[:MAX_UNLISTED] + listed[:places]
