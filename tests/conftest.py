"""Shared fixtures: real compose Postgres in an isolated kb_test schema
(created/dropped per session), Ollama mocked with deterministic embeddings
(CLAUDE.md: real-DB tests, mock only Ollama).
"""

from __future__ import annotations

import atexit
import hashlib
import math
import os
import random
import sys
import tempfile
from pathlib import Path

import pytest

# A test run may name its own throwaway database (a parallel runner gives each process
# one). Test-only, and read before the scrub below removes every KB_* name.
_TEST_DB_URL = os.environ.get("KB_TEST_DB_URL", "")
# Clear every Settings environment name before importing kbcore. All fields are
# KB_* except these three; the guard test checks this assumption as fields evolve.
for _name in tuple(os.environ):
    if _name.upper().startswith("KB_") or _name.upper() in {
        "OLLAMA_URL",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
    }:
        del os.environ[_name]
os.environ["KB_ENV_FILE"] = ""
# Preserve the process-wide live-data guard before importing the DB layer.
os.environ["KB_TEST_GUARD"] = "1"

from kbcore.config import Settings, settings  # noqa: E402

# One private directory per test session: the child settings file and the four data
# directories. A child process (kb-mcp in the smoke test, a script) reads the settings
# file and so never falls back to the live ~/kb/raw, ~/kb/state, ~/kb/inbox or
# ~/kb/backups. The autouse fixtures below still give each test its own raw/state dirs.
_test_env_dir = tempfile.TemporaryDirectory(prefix="kb-test-env-")
atexit.register(_test_env_dir.cleanup)
_test_tmp = Path(_test_env_dir.name)
for _dir in ("inbox", "raw", "backups", "state"):
    (_test_tmp / _dir).mkdir()

TEST_OVERRIDES = {
    "kb_db_connect_retry_secs": 0.0,
    "kb_embed_query_prefix": "",
    "kb_weekly_report": False,
    "kb_drain_weekend_tail_hours": 0.0,  # else a drain test stops early on a Sunday afternoon
    "kb_notify_url": "",
    "kb_notify_topic": "",
    "kb_notify_token": "",
    "kb_token": "kbtest-" + "0" * 32,
    "kb_inbox": _test_tmp / "inbox",
    "kb_raw": _test_tmp / "raw",
    "kb_backups": _test_tmp / "backups",
    "kb_state_dir": _test_tmp / "state",
}
_repo_settings = Settings(_env_file=Path(__file__).resolve().parents[1] / ".env")
DB_CREDENTIALS = (
    all(
        name in _repo_settings.model_fields_set and bool(getattr(_repo_settings, name))
        for name in ("kb_db_url", "kb_db_password")
    )
    and _repo_settings.kb_db_password != "change-me"
)
for _name, _value in TEST_OVERRIDES.items():
    setattr(settings, _name, _value)
if DB_CREDENTIALS:
    settings.kb_db_url = _TEST_DB_URL or _repo_settings.kb_db_url
    settings.kb_db_password = _repo_settings.kb_db_password

# Child processes inherit only the file path, never the password itself.
_test_env_path = _test_tmp / "settings.env"
_fd = os.open(_test_env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(_fd, "w", encoding="utf-8") as _env:
    _values = dict(TEST_OVERRIDES)
    if DB_CREDENTIALS:
        _values.update(kb_db_url=settings.kb_db_url, kb_db_password=settings.kb_db_password)
    for _name, _value in _values.items():
        # Single quotes: python-dotenv takes the value literally (no ${...} expansion).
        _text = str(_value).lower() if isinstance(_value, bool) else str(_value)
        if "'" in _text or "\n" in _text:
            raise RuntimeError(f"test setting {_name} cannot be written to the child env file")
        _env.write(f"{_name.upper()}='{_text}'\n")
os.environ["KB_ENV_FILE"] = str(_test_env_path)
SESSION_SETTINGS = settings.model_dump()
SESSION_DEFAULTS = Settings(_env_file=None).model_dump()
DB_SKIP_REASON = "compose Postgres not reachable" if DB_CREDENTIALS else "no DB credentials"

from kbcore import db, embed, llm_caps, triage_rest  # noqa: E402
from kbcore.migrate import migrate  # noqa: E402


def _db_available() -> bool:
    # The import-time reachability probe legitimately hits public (SELECT 1), so
    # it opts in explicitly; it never writes.
    if not DB_CREDENTIALS:
        return False
    try:
        conn = db.connect(schema="public", allow_public=True)
        try:
            return conn.execute("SELECT 1").fetchone()[0] == 1
        finally:
            conn.close()
    except Exception:
        return False


DB_UP = _db_available()


def fake_vector(text: str) -> list[float]:
    """Deterministic pseudo-embedding: seeded by content hash, unit-normalized.

    Identical text ⇒ identical vector; different text ⇒ (almost surely)
    near-orthogonal vectors. Keyword search carries relevance in tests; the
    vector leg just has to be deterministic and well-formed.
    """
    seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")
    rng = random.Random(seed)
    v = [rng.gauss(0, 1) for _ in range(settings.kb_embed_dim)]
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


@pytest.fixture(autouse=True)
def _no_leaked_log_record_factory(monkeypatch):
    """kbcore.logsafe.install() swaps the PROCESS-WIDE LogRecord factory, and
    consolidate.main() — which ~40 tests drive — calls it. Left installed, every
    later test's log output is silently redacted, so a "this secret is never
    logged" assertion could no longer fail. Each test gets the factory it started
    with back, and install() stays callable."""
    import logging

    from kbcore import logsafe

    original = logging.getLogRecordFactory()
    monkeypatch.setattr(logsafe, "_installed", False)
    monkeypatch.setattr(logsafe, "_max_message", logsafe._MAX_MESSAGE)
    yield
    logging.setLogRecordFactory(original)


@pytest.fixture(autouse=True)
def _no_ambient_search_miss_count(monkeypatch):
    """push_run_digest counts the day's zero-hit searches (kbcore.search_misses).
    search_misses is TELEMETRY and outlives the kb fixture's per-test truncate,
    so rows minted by one test's searches would leak a 'search misses: N' line
    into any later digest assertion. Pin the ambient count to 0; tests that
    exercise the line re-patch or stash the counts key themselves.
    """
    from kbcore import search_misses

    monkeypatch.setattr(search_misses, "count_since", lambda *a, **kw: 0)


@pytest.fixture(autouse=True)
def fake_embeddings(monkeypatch):
    """Mock Ollama for every test: embed_texts returns deterministic vectors."""
    # **kw so the stub keeps matching the real signature: embed_texts gained a
    # timeout kwarg (the read path uses a shorter budget than the drain), and a
    # stub that silently rejects new kwargs turns a signature change into a
    # confusing TypeError in unrelated tests.
    monkeypatch.setattr(embed, "embed_texts", lambda texts, **kw: [fake_vector(t) for t in texts])


@pytest.fixture(autouse=True)
def _no_embed_identity_network(monkeypatch):
    """The eval's embed-runtime identity GETs (kbcore.embed_identity._get) never leave
    the box in a test: a test that swaps the real embed_texts back in records a REAL
    configured host as the probe's server, and the identity read would then GET it.
    Refused here (the read fails open: key absent + one warning); tests of the
    identity read patch ``_get`` (or restore it and patch ``httpx.get``)."""
    from kbcore import embed_identity

    def _refuse(url):
        raise RuntimeError(f"network refused in tests: GET {url}")

    monkeypatch.setattr(embed_identity, "_get", _refuse)


@pytest.fixture(autouse=True)
def _neutral_feature_flags(monkeypatch):
    """Clear process-wide counters between tests."""
    llm_caps.CUT_COUNTERS.clear()
    triage_rest.take_counts()  # KB 68379: nor a rested-row count


@pytest.fixture(autouse=True)
def _reset_scope():
    """Reset the per-request principal scope between tests (per-project sharing).

    A test (or an in-process ``build_app()``) may flip server-mode or leave a
    principal cached; without this, a later kbcore-direct test could fail-closed or
    see a stale grantee. Guarantees every test starts as the implicit OWNER.
    """
    from kbcore import principals, scope

    scope._reset_server_mode()
    principals._clear_cache()
    yield
    scope._reset_server_mode()
    principals._clear_cache()


@pytest.fixture(scope="session", autouse=True)
def _force_test_schema():
    """Belt-and-suspenders isolation (autouse): point ``settings.kb_db_schema`` at
    ``kb_test`` for the ENTIRE session, independent of any fixture request.

    The kb/kb_schema fixtures below still create + migrate kb_test on demand, but
    that flip only happened when a test asked for them. A DB-touching test that
    forgot the fixture ran SQL against the live ``public`` schema — the exact
    failure mode that once truncated live data (a sub-agent-written test). With
    this autouse guard the pointer is NEVER ``public`` during tests: a stray
    write hits a possibly-missing ``kb_test`` (loud error), never live data.
    """
    original = settings.kb_db_schema
    settings.kb_db_schema = "kb_test"
    try:
        yield
    finally:
        settings.kb_db_schema = original


def _admin_ddl(sql: str) -> None:
    """Run one autocommit DDL statement against public — the ONLY sanctioned
    public access in the test process (creates/drops the kb_test schema; never
    touches public DATA). Uses the schema param so the global pointer is never
    flipped to 'public' (that flip was the truncation window)."""
    conn = db.connect(schema="public", allow_public=True)
    conn.autocommit = True
    try:
        conn.execute(sql)
    finally:
        conn.close()


# ONE pytest process on kb_test at a time (review #8 H1). The schema is shared by
# every suite run on this box, and a concurrent process's session teardown (DROP
# SCHEMA kb_test CASCADE) mid-run produced ~27 spurious failures on ship day. A
# session-level advisory lock on a dedicated admin connection — BLOCKING, so the
# second run waits instead of failing — serialises them. Fixed bigint key, far
# above kbcore.db.advisory_lock's schema-scoped keys (< 2**32), so it can never
# collide with a nightly; it touches no table (schema-per-process stays Wave I).
KB_TEST_SESSION_LOCK_KEY = 0x6B62_7465_7374  # 'kbtest'


@pytest.fixture(scope="session", autouse=True)
def _kb_test_session_lock():
    """Hold the kb_test session lock for the whole run; released at teardown."""
    if not DB_UP:
        yield
        return
    conn = db.connect(schema="public", allow_public=True)  # sanctioned admin path; no data access
    conn.autocommit = True
    try:
        key = (KB_TEST_SESSION_LOCK_KEY,)
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", key).fetchone()[0]:
            print("\n[conftest] another test session holds kb_test; waiting", file=sys.stderr)
            conn.execute("SELECT pg_advisory_lock(%s)", key)
        yield
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (KB_TEST_SESSION_LOCK_KEY,))
        conn.close()


@pytest.fixture(scope="session")
def kb_schema(_kb_test_session_lock):
    """Session-scoped isolated schema kb_test with the full migrated layout —
    always created and dropped UNDER the session lock above."""
    if not DB_UP:
        pytest.skip(DB_SKIP_REASON)
    # kb_test must exist before any kb_test-targeted connect (db.connect refuses a
    # missing non-public schema). Created via the sanctioned admin DDL path — the
    # process-wide schema pointer stays 'kb_test' (set by _force_test_schema)
    # throughout, so no window ever resolves a test connection to public.
    _admin_ddl("DROP SCHEMA IF EXISTS kb_test CASCADE")
    _admin_ddl("CREATE SCHEMA kb_test")
    try:
        migrate()  # targets settings.kb_db_schema == 'kb_test'
        yield
    finally:
        _admin_ddl("DROP SCHEMA IF EXISTS kb_test CASCADE")


_KB_TEST_TABLES = (
    "access_log",
    "review_queue",
    "relations",
    "entities",
    "chunks",
    "items",
    "sources",
    "projects",
    "session_checkpoints",
    "ingest_queue",
    "ingest_resend_events",
    "principal_grants",
    "principals",
    "enrolment_codes",
    "search_misses",
    "consolidation_requests",
    "contradiction_judgements",
    "deep_search_jobs",
    "mail_messages",
    "mail_posts",
    "mail_members",
    "mail_channels",
    "mail_boxes",
    "mail_pool_projects",
    "mail_pools",
)


@pytest.fixture(autouse=True)
def _isolated_raw_store(tmp_path_factory, monkeypatch):
    """Point KB_RAW at a per-session temp dir instead of the real ~/kb/raw.

    Two reasons, both learned the hard way:

    * The archive is CONTENT-ADDRESSED and archive_raw never overwrites an
      existing blob. So a blob written by a buggy run is reused by every later
      run, and a bug outlives the code that caused it — a NUL-byte document was
      "failing" long after the fix, because the test kept reading the mangled
      blob from before it.
    * Tests were writing into the production raw store, which is tarred into
      every off-site backup. Test fixtures do not belong in the owner's backups,
      and this is the same class of mistake as the live-schema truncations this
      repo has already suffered.
    """
    from kbcore.config import settings

    monkeypatch.setattr(settings, "kb_raw", tmp_path_factory.mktemp("kb_raw"))
    yield


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path, monkeypatch):
    """Point KB_STATE_DIR at a per-test temp dir instead of the real ~/kb/state.

    consolidate.main()'s tail now arms/disarms the AC-restore trigger
    (kbworker.powerguard.record_battery_pause), so any test driving main() with
    a battery stop would otherwise write a real battery-pause.json that the live
    kb-ac-restore.timer acts on — a test could literally restart the owner's
    nightly. Same hermeticity class as _isolated_raw_store.
    """
    monkeypatch.setattr(settings, "kb_state_dir", tmp_path / "kb_state")
    yield


@pytest.fixture()
def each_pass_a_night(monkeypatch):
    """Count every evidence pass as a new night (the KB 61594 gap off), for tests whose premise
    is "night 1, night 2" run back to back. The night rule itself: tests/test_evidence_nights.py."""
    from datetime import timedelta

    from kbcore import evidence

    monkeypatch.setattr(evidence, "STREAK_MIN_GAP", timedelta(0))


@pytest.fixture()
def kb(kb_schema):
    """Function-scoped clean slate inside kb_test (truncate, keep layout).

    The TRUNCATE is FULLY SCHEMA-QUALIFIED (``kb_test.<table>``), the definitive
    close of the third-incident truncation (2026-07-21): concurrent pytest
    processes share one ``kb_test`` schema, and one process's session-teardown
    ``DROP SCHEMA kb_test`` could fire between another's ``current_schema()``
    check (passed — the schema still existed) and its TRUNCATE. With UNQUALIFIED
    names the now-missing kb_test made ``TRUNCATE items`` resolve through the
    ``search_path`` fallback to ``public.items`` and wipe live data. Qualifying
    every table means a vanished kb_test makes ``TRUNCATE kb_test.items`` ERROR
    ("relation does not exist") — loud, never a public write. The
    current_schema() + pointer asserts stay as belt-and-suspenders.
    """
    schema = settings.kb_db_schema
    if schema != "kb_test":  # the pointer must NEVER be public/anything-else here
        raise RuntimeError(f"live-data guard: settings.kb_db_schema={schema!r} is not 'kb_test'")
    with db.transaction() as conn:
        current = conn.execute("SELECT current_schema()").fetchone()[0]
        if current != "kb_test":
            raise RuntimeError(
                f"live-data guard: refusing TRUNCATE, current_schema()={current!r} is not 'kb_test'"
            )
        qualified = ", ".join(f"{schema}.{t}" for t in _KB_TEST_TABLES)
        conn.execute(f"TRUNCATE {qualified} RESTART IDENTITY CASCADE")  # noqa: S608 — schema const
    yield
