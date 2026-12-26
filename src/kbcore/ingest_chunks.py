"""Store the passages of an item in its ingestion transaction."""

import hashlib
import json

import psycopg

from kbcore import embed as embed_mod
from kbcore.config import settings


def insert_chunks(
    conn: psycopg.Connection, item_id: int, chunks: list[str], *, defer: bool
) -> None:
    """Embed and insert chunks, reusing embeddings for identical text (DATA-1)."""
    hashes = [hashlib.sha256(c.encode()).hexdigest() for c in chunks]
    # A null model leaves the report for reembed, even if the configured model never changes.
    if defer:
        conn.cursor().executemany(
            "INSERT INTO chunks (item_id, ord, text, text_hash) VALUES (%s, %s, %s, %s)",
            [(item_id, i, text, hashes[i]) for i, text in enumerate(chunks)],
        )
        return

    rows = conn.execute(
        """
        SELECT DISTINCT ON (text_hash) text_hash, embedding::text FROM chunks
        WHERE text_hash = ANY(%s) AND embed_model = %s AND embedding IS NOT NULL
        """,
        (hashes, settings.kb_embed_model),
    ).fetchall()
    known = {h: e for h, e in rows}

    # Dedupe by hash before embedding: identical chunk texts embed once.
    missing: dict[str, str] = {}
    for c, h in zip(chunks, hashes, strict=True):
        if h not in known and h not in missing:
            missing[h] = c
    if missing:
        vectors = embed_mod.embed_texts(list(missing.values()))
        for h, vec in zip(missing.keys(), vectors, strict=True):
            known[h] = json.dumps(vec, separators=(",", ":"))

    conn.cursor().executemany(
        """
        INSERT INTO chunks (item_id, ord, text, text_hash, embedding, embed_model)
        VALUES (%s, %s, %s, %s, %s::vector, %s)
        """,
        [
            (item_id, ord_, text, h, known[h], settings.kb_embed_model)
            for ord_, (text, h) in enumerate(zip(chunks, hashes, strict=True))
        ],
    )
