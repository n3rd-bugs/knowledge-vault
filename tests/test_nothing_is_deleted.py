"""Automation never deletes knowledge (CLAUDE.md rule 5): a guard over the code, and a test of
each of the two nightly steps that do delete something."""

from __future__ import annotations

import ast
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from kbcore import db, documents, enrolment
from kbcore.config import settings
from kbcore.ingest import ingest
from tests.conftest import DB_SKIP_REASON, DB_UP

SRC = Path(__file__).resolve().parents[1] / "src"
_SQL = re.compile(r"\b(?:delete\s+from|truncate|drop\s+(?:table|schema))\b[ \n]*(\w*)", re.I)

# Every table that code may delete rows of. None of them holds knowledge; items, sources,
# chunks, relations and both queues must never be here.
ROWS = {
    ("kbcore/enrolment.py", "enrolment_codes"),  # long expired, nightly
    ("kbcore/search_misses.py", "search_misses"),  # counters of old searches, weekly
    ("kbcore/mail_pools.py", "mail_pools"),  # the owner, on the mail page
    ("kbcore/mail_pools.py", "mail_pool_projects"),
    ("kbcore/principals.py", "principal_grants"),  # the owner takes a right away
    ("kbcore/project_groups.py", "principal_grants"),
    ("kbcore/group_leftovers.py", "principal_grants"),
    ("kbcore/said.py", "said_passages"),  # copies of the queue, only by the owner's command
}
# Every function that deletes a file. None of them may reach the archive of originals.
FILES = {
    ("kbcli/batch_all_cmds.py", "carry_out"),  # what the last preview showed, once it is done
    ("kbcli/batch_all_cmds.py", "refuse"),
    ("kbcli/batch_files.py", "clear"),  # texts and answers of a review batch that is carried out
    ("kbcli/batch_files.py", "folder"),  # ... and those of any other after a week
    ("kbcore/boot.py", "record_clean_shutdown"),  # the mark of a running server
    ("kbcore/documents.py", "discard_upload"),  # parts of an upload, never the document
    ("kbcore/documents.py", "put_document"),
    ("kbcore/documents.py", "sweep_staging"),  # nightly
    ("kbcore/hook_release.py", "_signer_line"),  # a second copy of the public key
    ("kbcore/hook_release.py", "publish"),  # a release that was not finished
    ("kbcore/llm_json.py", "record_unparseable"),  # old answers of a model, for debugging
    ("kbcore/offsite_config.py", "_atomic_write"),  # a temporary file
    ("kbcore/offsite_config.py", "clear_rclone_cred"),  # the owner disconnects Drive
    ("kbcore/offsite_config.py", "store_drive_token"),
    ("kbworker/help_pack.py", "write_private"),  # a file of the same count, written again
    ("kbworker/powerguard.py", "record_battery_pause"),  # the mark of a pause
    ("kbworker/watcher.py", "process_file"),  # a dropped file, once it is stored
}


def _code() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC.rglob("*.py")):
        yield str(path.relative_to(SRC)), ast.parse(path.read_text(encoding="utf-8"))


def _docstrings(tree: ast.Module) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    first = [node.body[0] for node in ast.walk(tree) if isinstance(node, owners) and node.body]
    return {id(line.value) for line in first if isinstance(line, ast.Expr)}


def test_no_code_deletes_knowledge():
    found = set()
    for name, tree in _code():
        spoken = _docstrings(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) not in spoken:
                    found |= {(name, table) for table in _SQL.findall(node.value)}
    assert found == ROWS


def test_no_code_deletes_an_original():
    found = set()
    for name, tree in _code():
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef):
                for node in ast.walk(function):
                    if isinstance(node, ast.Attribute) and (
                        node.attr in ("unlink", "rmtree", "rmdir")
                        or ast.unparse(node) in ("os.remove", "os.removedirs")
                    ):
                        found.add((name, function.name))
    assert found == FILES


@pytest.mark.skipif(not DB_UP, reason=DB_SKIP_REASON)
def test_the_nightly_sweep_takes_only_codes_that_expired_long_ago(kb_schema):
    item = ingest("acme", "note", "a note", "it stays")
    with db.transaction() as conn:
        for days in (-1, 1, 29, 31, 400):  # days since the code expired
            conn.execute(
                "INSERT INTO enrolment_codes (code_hash, issued_to, grants_owner, expires_at) "
                "VALUES (%s, 'owner', true, now() - make_interval(days => %s))",
                (f"hash{days}", days),
            )
    assert enrolment.sweep_expired() == 2
    with db.connect() as conn:
        left = {r[0] for r in conn.execute("SELECT code_hash FROM enrolment_codes").fetchall()}
        assert conn.execute("SELECT status FROM items WHERE id = %s", (item,)).fetchone()
    assert left == {"hash-1", "hash1", "hash29"}
    assert enrolment.sweep_expired() == 0


def test_the_nightly_sweep_takes_only_abandoned_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "kb_raw", tmp_path)
    parts = tmp_path / ".uploads"
    parts.mkdir()
    old = time.time() - (documents.STAGING_TTL_HOURS + 1) * 3600
    names = {"abandoned.part": old, "running.part": time.time(), "something-else.txt": old}
    for path, at in [(parts / name, at) for name, at in names.items()] + [
        (tmp_path / "original.gz", old),
        (tmp_path / "original.part", old),  # not in the folder of the uploads
    ]:
        path.write_text("bytes")
        os.utime(path, (at, at))
    assert documents.sweep_staging() == 1
    assert {p.name for p in parts.iterdir()} == {"running.part", "something-else.txt"}
    assert (tmp_path / "original.gz").exists() and (tmp_path / "original.part").exists()
