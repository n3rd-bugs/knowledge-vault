"""Real-DB tests for the migration runner (against the compose Postgres).

Regression coverage for the Phase 0 rollback bug: a SELECT outside a
transaction block opened psycopg's implicit transaction, demoting the
migration's transaction() to a savepoint that conn.close() rolled back —
migrate printed "applied" but persisted nothing.
"""

from __future__ import annotations

import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kbcore import db
from kbcore.migrate import MIGRATIONS_DIR, migrate
from tests.conftest import DB_SKIP_REASON, DB_UP

# conftest's probe: a plain db.ping() here is refused by the live-data guard, and these
# tests then skipped themselves on every run.
needs_db = pytest.mark.skipif(not DB_UP, reason=DB_SKIP_REASON)

CHECKSUMS = Path(__file__).with_name("migrations.sha256")


def test_an_applied_migration_never_changes():
    """A database that has applied a file never runs it again, while every test starts from
    an empty one: a change to an old file passed here and was missing where it mattered."""
    lines = CHECKSUMS.read_text().splitlines()
    known = {name: digest for digest, name in (line.split() for line in lines)}
    files = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in MIGRATIONS_DIR.glob("*.sql")
    }
    assert files == known, (
        "a migration that is on any server must stay as it is: write a new one. For a new one: "
        "(cd migrations && sha256sum *.sql) > tests/migrations.sha256"
    )


@needs_db
def test_migrate_persists_and_is_idempotent(kb_schema):
    # Run against the ISOLATED kb_test schema (the kb_schema fixture already
    # created + migrated it). Asserting the layout in kb_test — not public — is
    # required now that db.connect() refuses to fall through a missing schema to
    # live public data (a test that touched public via that fallback is exactly
    # the isolation hole this batch closed).
    with db.connect() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'kb_test'"
            ).fetchall()
        }
    expected = {
        "schema_migrations",
        "projects",
        "sources",
        "items",
        "chunks",
        "entities",
        "relations",
        "access_log",
        "review_queue",
        "session_checkpoints",
    }
    assert expected <= tables, f"missing tables: {expected - tables}"

    # Second run must be a no-op (idempotent).
    assert migrate() == []


@needs_db
@pytest.mark.parametrize(
    ("lookup", "index"),
    [
        (
            "SELECT text_hash, embedding::text FROM chunks WHERE text_hash = ANY(%s) "
            "AND embed_model = 'm' AND embedding IS NOT NULL",
            "chunks_text_hash_idx",
        ),
        (
            "SELECT id FROM review_queue WHERE item_id = ANY(%s::bigint[]) AND resolved = false",
            "review_queue_item_idx",
        ),
    ],
)
def test_a_lookup_for_each_item_has_an_index(kb_schema, lookup, index):
    """The first one runs for every stored item, and read all chunks each time."""
    with db.connect() as conn:
        conn.execute("SET LOCAL enable_seqscan = off")  # the test tables are nearly empty
        rows = conn.execute(f"EXPLAIN {lookup}", (["1"],)).fetchall()
    assert index in "\n".join(r[0] for r in rows)


@needs_db
def test_a_note_can_be_saved_while_the_symbol_indexes_are_built(kb):
    """Whoever saves a note writes items first and chunks second. A migration that takes the
    two tables the other way round and a save wait for each other; Postgres then ends one."""
    sql = (MIGRATIONS_DIR / "026_symbol_index.sql").read_text(encoding="utf-8")

    def build() -> None:
        with db.transaction() as conn:
            conn.execute(sql)

    with db.transaction() as conn:
        conn.execute("INSERT INTO projects (name) VALUES ('acme')")
        conn.execute("DROP INDEX chunks_text_trgm_idx, items_title_trgm_idx")
    try:
        with ThreadPoolExecutor(1) as pool:
            with db.transaction() as save:
                item = save.execute(
                    "INSERT INTO items (project, type, title, body) "
                    "VALUES ('acme', 'note', 'the bus', 'It has two lines.') RETURNING id"
                ).fetchone()[0]
                building = pool.submit(build)
                for _ in range(500):
                    if save.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                        "AND relation = 'items'::regclass AND database = "
                        "(SELECT oid FROM pg_database WHERE datname = current_database()))"
                    ).fetchone()[0]:
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail("the migration never waited for the save")
                save.execute(
                    "INSERT INTO chunks (item_id, ord, text, text_hash) VALUES (%s, 0, 't', 'h')",
                    (item,),
                )
            building.result(30)
    finally:
        build()  # the other tests need both indexes
