"""Phase 3 — repo docs scanner: Invariant 9 (zero source files), dedupe, mapping.

Creates a real throwaway git repo in tmp; the required test asserts README/docs
are ingested and .c/.py source files are NOT (PLAN.md §11 Phase 3 / Invariant 9).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from kbcore import db
from kbcore.config import settings
from kbcore.errors import KBError
from kbcore.ingest import ingest
from kbcore.items import archive_item, set_project
from kbworker import reposcan
from kbworker.reposcan import is_doc_path, scan_repo

pytestmark = pytest.mark.usefixtures("kb")


@pytest.fixture(autouse=True)
def _tmp_raw(tmp_path, monkeypatch):
    """Keep raw archives off the real ~/kb during tests."""
    monkeypatch.setattr(settings, "kb_raw", tmp_path / "kbraw")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _init_bare_git(repo: Path) -> None:
    """git init + identity in an existing dir (for tests that supply their own files)."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "KB Test")


def _init_fixture_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "KB Test")
    (repo / "README.md").write_text("# Fixture\n\nThis repo documents the widget frobnicator.")
    (repo / "docs").mkdir()
    (repo / "docs" / "design.md").write_text("# Design\n\nThe design uses an SPI bus at 8 MHz.")
    (repo / "src").mkdir()
    (repo / "src" / "main.c").write_text("int main(void){ return 0; }\n")
    (repo / "app.py").write_text("print('hello world')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


def _git_uris() -> list[str]:
    with db.connect() as conn:
        return [r[0] for r in conn.execute("SELECT uri FROM sources WHERE kind = 'git'").fetchall()]


def _item_count() -> int:
    with db.connect() as conn:
        return conn.execute("SELECT count(*) FROM items").fetchone()[0]


def test_non_utf8_filename_does_not_abort_scan(tmp_path):
    # Fix-review regression: with core.quotePath=false git emits raw name bytes;
    # a strict UTF-8 decode in _git would crash _tracked_files uncaught and let
    # scan_all abort the whole daily pass. errors="replace" keeps the scan alive
    # (the odd-named file is skipped, the good README still ingests).
    repo = tmp_path / "latin1repo"
    _init_bare_git(repo)
    (repo / "README.md").write_text("# Good\n\nDocuments the frobnicator widget.")
    (repo / "docs").mkdir()
    # a tracked file whose name is legacy latin-1 (byte 0xe9) — invalid UTF-8
    bad_path = bytes(repo / "docs") + b"/r\xe9sum\xe9.md"
    fd = os.open(bad_path, os.O_CREAT | os.O_WRONLY, 0o644)
    os.write(fd, b"# Non-utf8 named doc\n")
    os.close(fd)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    summary = scan_repo(repo)  # must not raise UnicodeDecodeError
    assert any("README.md" in u for u in summary.ingested), "good README still ingested"


def test_is_doc_path_never_matches_source_even_under_adr():
    # Invariant 9 hard guard: an allowed directory cannot smuggle in source.
    assert is_doc_path("README.md")
    assert is_doc_path("README")
    assert is_doc_path("docs/design.md")
    assert is_doc_path("adr/0001-choice.md")
    assert is_doc_path("CHANGELOG")
    assert not is_doc_path("adr/gen.py")  # source under adr/ stays out
    assert not is_doc_path("src/main.c")
    assert not is_doc_path("app.py")
    assert not is_doc_path("docs/schema.sql")
    assert not is_doc_path("scripts/build.sh")


def test_reposcan_ingests_docs_and_zero_source(tmp_path):
    repo = tmp_path / "motor-ctl"
    _init_fixture_repo(repo)

    summary = scan_repo(repo)

    assert summary.project == "motor-ctl", "fallback to repo dir name when unmapped"
    assert summary.commit is not None
    assert set(summary.ingested) == {"motor-ctl:README.md", "motor-ctl:docs/design.md"}

    uris = _git_uris()
    assert any(u.endswith("README.md") for u in uris)
    assert any(u.endswith("docs/design.md") for u in uris)
    assert not any(u.endswith(".c") or u.endswith(".py") for u in uris), "zero source files"
    assert _item_count() == 2


def test_reposcan_rerun_adds_nothing(tmp_path):
    repo = tmp_path / "aq-repo"
    _init_fixture_repo(repo)

    first = scan_repo(repo)
    assert first.saved == 2
    before = _item_count()

    second = scan_repo(repo)
    assert second.saved == 0
    assert second.skipped_dupes == 2
    assert _item_count() == before, "content-hash dedupe makes re-runs no-ops"


def test_reposcan_honors_project_mapping(tmp_path):
    repo = tmp_path / "fw-repo"
    _init_fixture_repo(repo)
    set_project("acme", domain="embedded", repos=[str(repo.resolve())])

    summary = scan_repo(repo)

    assert summary.project == "acme", "projects.repos mapping wins over dir name"
    with db.connect() as conn:
        projects = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT project FROM sources WHERE kind = 'git'"
            ).fetchall()
        }
    assert projects == {"acme"}


def test_scan_all_iterates_configured_repos(tmp_path, monkeypatch):
    repo = tmp_path / "active-repo"
    _init_fixture_repo(repo)
    monkeypatch.setattr(reposcan.settings, "kb_git_repos", str(repo), raising=False)
    summaries = reposcan.scan_all()
    assert len(summaries) == 1
    assert summaries[0].saved == 2


def test_is_doc_path_readme_requires_doc_extension():
    # Defect #3/#4: README/CHANGELOG branch must gate on a doc extension.
    assert not is_doc_path("README.pdf")
    assert not is_doc_path("CHANGELOG.gz")
    assert not is_doc_path("docs/README.png")
    assert not is_doc_path("README.ex")  # uncovered source ext no longer slips through
    assert is_doc_path("README.md")
    assert is_doc_path("README")  # extensionless plain-text README still allowed
    assert is_doc_path("CHANGELOG")
    assert is_doc_path("README.rst")


def test_reposcan_skips_symlinked_docs(tmp_path):
    # Defect #1: a doc-named symlink must never be dereferenced and ingested.
    repo = tmp_path / "repo"
    _init_bare_git(repo)
    (repo / "secret.py").write_text(f"SECRET_KEY = 'ghp_{'0' * 36}'\n")
    (repo / "README.md").write_text("# Real\n\nThis documents the widget.")
    (repo / "docs").mkdir()
    (repo / "docs" / "design.md").write_text("# Design\n\nA real design doc.")
    os.symlink("../secret.py", repo / "docs" / "evil.md")  # -> tracked source file
    os.symlink("/etc/hostname", repo / "docs" / "host.md")  # -> arbitrary host file
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    summary = scan_repo(repo)

    assert set(summary.ingested) == {"repo:README.md", "repo:docs/design.md"}
    assert _item_count() == 2
    with db.connect() as conn:
        bodies = [r[0] for r in conn.execute("SELECT body FROM items").fetchall()]
    assert not any("SECRET_KEY" in b for b in bodies), "symlinked source never ingested"


def test_reposcan_survives_a_bad_doc(tmp_path):
    # Defect #2 (updated): a doc with NUL bytes must not abort the scan. Since
    # scrub now strips \x00 (Postgres TEXT can't store it), the doc ingests
    # cleanly — NUL-free — rather than erroring out; the scan completes either
    # way. This is strictly better: the doc's content is no longer lost.
    repo = tmp_path / "repo2"
    _init_bare_git(repo)
    (repo / "README.md").write_text("# Good\n\nA good readme about the frobnicator.")
    (repo / "docs").mkdir()
    (repo / "docs" / "bad.md").write_bytes(b"# Bad\n\x00\x00 embedded nul bytes here")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    summary = scan_repo(repo)

    assert "repo2:README.md" in summary.ingested
    assert summary.errors == 0, "the NUL doc no longer errors — scrub strips \\x00"
    assert "repo2:docs/bad.md" in summary.ingested
    with db.connect() as conn:
        body = conn.execute(
            "SELECT body FROM items i JOIN sources s ON s.id = i.source_id "
            "WHERE s.uri = 'repo2:docs/bad.md'"
        ).fetchone()[0]
    assert "\x00" not in body and "embedded nul bytes" in body


def test_git_absent_raises_kberror_not_traceback(tmp_path, monkeypatch):
    # Defect #5: FileNotFoundError from a missing git binary is wrapped as a
    # clean KBError, not a bare traceback out of the CLI.
    repo = tmp_path / "repo3"
    _init_fixture_repo(repo)  # real .git so scan_repo gets past the .git check

    def raise_fnf(*a, **k):
        raise FileNotFoundError("git: command not found")

    monkeypatch.setattr(reposcan.subprocess, "run", raise_fnf)
    with pytest.raises(KBError):
        scan_repo(repo)


def test_reposcan_ingests_non_ascii_doc_name(tmp_path):
    # Defect #6: core.quotePath=false so non-ASCII doc filenames are matched.
    repo = tmp_path / "repo4"
    _init_bare_git(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "résumé.md").write_text("# Résumé\n\nProject résumé notes.")
    (repo / "README.md").write_text("# R\n\nreadme body")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    summary = scan_repo(repo)

    assert any(u.endswith("résumé.md") for u in summary.ingested), "non-ASCII doc ingested"


# --- doc-refresh auto-supersede (auto-resolution tier 1a) ----------------------------


def _statuses_for_uri(uri: str) -> list[tuple[int, str, int | None]]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT i.id, i.status, i.superseded_by FROM items i "
            "JOIN sources s ON s.id = i.source_id "
            "WHERE s.kind='git' AND s.uri = %s ORDER BY i.id",
            (uri,),
        ).fetchall()


def test_changed_doc_supersedes_previous_revision(kb, tmp_path):
    repo = tmp_path / "refresh-repo"
    _init_fixture_repo(repo)
    first = scan_repo(repo)
    assert first.saved == 2 and first.superseded == 0

    (repo / "README.md").write_text("# Fixture\n\nThe frobnicator now uses I2C, not SPI.")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "update readme")
    second = scan_repo(repo)
    assert second.saved == 1, "only the changed doc re-ingests"
    assert second.superseded == 1, "the stale revision was auto-superseded"

    rows = _statuses_for_uri("refresh-repo:README.md")
    assert len(rows) == 2
    old, new = rows
    assert old[1] == "superseded" and old[2] == new[0], "old -> superseded_by new"
    assert new[1] == "active"
    with db.connect() as conn:
        reason = conn.execute(
            "SELECT supersede_reason FROM items WHERE id = %s", (old[0],)
        ).fetchone()[0]
    assert "newer revision" in reason


def test_doc_refresh_flag_off_leaves_both_active(kb, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "kb_auto_supersede_doc_refresh", False)
    repo = tmp_path / "noflag-repo"
    _init_fixture_repo(repo)
    scan_repo(repo)
    (repo / "README.md").write_text("# Fixture\n\nChanged content, flag off.")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "update")
    second = scan_repo(repo)
    assert second.superseded == 0
    statuses = [r[1] for r in _statuses_for_uri("noflag-repo:README.md")]
    assert statuses == ["active", "active"], "flag off preserves old behavior"


def test_multiple_stale_revisions_all_superseded(kb, tmp_path):
    repo = tmp_path / "multi-repo"
    _init_fixture_repo(repo)
    scan_repo(repo)
    # two more revisions, the middle one scanned with the flag OFF to build backlog
    from kbcore.config import settings as cfg

    (repo / "README.md").write_text("rev 2")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "r2")
    cfg_orig = cfg.kb_auto_supersede_doc_refresh
    cfg.kb_auto_supersede_doc_refresh = False
    try:
        scan_repo(repo)  # rev2 ingests, rev1 stays active (backlog)
    finally:
        cfg.kb_auto_supersede_doc_refresh = cfg_orig
    (repo / "README.md").write_text("rev 3")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "r3")
    third = scan_repo(repo)
    assert third.superseded == 2, "both stale revisions retire at once"
    rows = _statuses_for_uri("multi-repo:README.md")
    assert [r[1] for r in rows] == ["superseded", "superseded", "active"]
    newest = rows[-1][0]
    assert all(r[2] == newest for r in rows[:-1]), "all point at the newest revision"


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def test_a_change_that_was_taken_back_shows_the_old_text_again(kb, tmp_path):
    """The KB knew the text, stored nothing, and went on showing the one that was taken back."""
    repo = tmp_path / "back-repo"
    _init_fixture_repo(repo)
    first = (repo / "README.md").read_text()
    scan_repo(repo)
    (repo / "README.md").write_text("# Fixture\n\nThe frobnicator now uses I2C, not SPI.")
    _commit(repo, "a mistake")
    scan_repo(repo)
    (repo / "README.md").write_text(first)
    _commit(repo, "take it back")

    third = scan_repo(repo)
    assert (third.saved, third.superseded) == (1, 1)
    rows = _statuses_for_uri("back-repo:README.md")
    assert [status for _id, status, _by in rows] == ["superseded", "superseded", "active"]
    assert [by for _id, _status, by in rows] == [rows[1][0], rows[2][0], None], "one line"
    with db.connect() as conn:
        shown = conn.execute("SELECT body FROM items WHERE id = %s", (rows[2][0],)).fetchone()[0]
    assert shown == first.strip()
    assert scan_repo(repo).saved == 0, "and the next day there is nothing to do"


def test_the_daily_scan_hides_what_git_no_longer_has(kb, tmp_path, monkeypatch):
    repo = tmp_path / "gone-repo"
    _init_fixture_repo(repo)
    monkeypatch.setattr(settings, "kb_git_repos", str(repo))
    uri = "gone-repo:docs/design.md"
    (first,) = reposcan.scan_all()
    assert (first.saved, first.gone, first.back) == (2, 0, 0)
    text = (repo / "docs" / "design.md").read_text()
    _git(repo, "rm", "-q", "docs/design.md")
    _commit(repo, "drop it")

    assert scan_repo(repo).gone == 0, "a scan by hand can be of any copy"
    (second,) = reposcan.scan_all()
    assert (second.gone, second.back) == (1, 0)
    assert [r[1] for r in _statuses_for_uri(uri)] == ["archived"]
    assert [r[1] for r in _statuses_for_uri("gone-repo:README.md")] == ["active"]
    (third,) = reposcan.scan_all()
    assert (third.gone, third.back) == (0, 0)

    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "design.md").write_text(text)
    _commit(repo, "and back")
    (fourth,) = reposcan.scan_all()
    assert (fourth.saved, fourth.gone, fourth.back) == (0, 0, 1)
    assert [r[1] for r in _statuses_for_uri(uri)] == ["active"]


def test_what_the_owner_archived_stays_archived(kb, tmp_path, monkeypatch):
    repo = tmp_path / "owner-repo"
    _init_fixture_repo(repo)
    monkeypatch.setattr(settings, "kb_git_repos", str(repo))
    reposcan.scan_all()
    ((item, _status, _by),) = _statuses_for_uri("owner-repo:README.md")
    archive_item(item, reason="noise")
    (summary,) = reposcan.scan_all()
    assert (summary.saved, summary.back) == (0, 0)
    assert [r[1] for r in _statuses_for_uri("owner-repo:README.md")] == ["archived"]


def test_an_empty_list_or_a_shared_folder_name_hides_nothing(kb, tmp_path, monkeypatch):
    one, other = tmp_path / "a" / "same", tmp_path / "b" / "same"
    for repo in (one, other):
        repo.parent.mkdir()
        _init_fixture_repo(repo)
    _git(other, "rm", "-q", "docs/design.md")
    _commit(other, "only one of them has it")
    monkeypatch.setattr(settings, "kb_git_repos", f"{one}:{other}")
    assert [s.gone for s in reposcan.scan_all()] == [0, 0]
    assert [r[1] for r in _statuses_for_uri("same:docs/design.md")] == ["active"]

    monkeypatch.setattr(settings, "kb_git_repos", str(one))
    monkeypatch.setattr(reposcan, "_tracked_files", lambda _repo: [])
    assert [s.gone for s in reposcan.scan_all()] == [0]
    assert [r[1] for r in _statuses_for_uri("same:docs/design.md")] == ["active"]


def _shown(project: str) -> list[tuple[str, str]]:
    """(address, title) of the documents that search can find."""
    with db.connect() as conn:
        return conn.execute(
            "SELECT s.uri, i.title FROM items i JOIN sources s ON s.id = i.source_id "
            "WHERE s.kind = 'git' AND i.project = %s AND i.status = 'active' ORDER BY i.title",
            (project,),
        ).fetchall()


@pytest.mark.parametrize("folder", ["service-token", "passwd", "client-secret", "api-key"])
def test_a_folder_named_like_a_secret_keeps_its_documents_apart(kb, tmp_path, monkeypatch, folder):
    """The address service-token:docs/design.md reads like a setting with its secret. The filter
    left one address for all documents: each replaced the one before, the next scan hid the last."""
    repo = tmp_path / folder
    _init_fixture_repo(repo)
    (repo / "docs" / "2026-12-24-plan-b2.md").write_text("# Plan\n\nThe bus gets a second line.")
    _commit(repo, "a plan")
    monkeypatch.setattr(settings, "kb_git_repos", str(repo))
    titles = ["README.md", "docs/2026-12-24-plan-b2.md", "docs/design.md"]
    # what the version before stored: every document under the address that the filter left
    for title in titles:
        ingest(folder, "spec", title, f"the old {title}", kind="git", uri=f"{folder}:{title}")

    (first,) = reposcan.scan_all()
    assert first.saved == 3
    for _day in range(2):
        shown = _shown(folder)
        assert sorted(title for _uri, title in shown) == sorted(titles)
        assert len({uri for uri, _title in shown}) == 3
        assert not any("REDACTED" in uri for uri, _title in shown)
        (again,) = reposcan.scan_all()
        assert (again.saved, again.gone, again.back) == (0, 0, 0)

    (repo / "README.md").write_text("# Fixture\n\nIt has two lines now.")
    _git(repo, "rm", "-q", "docs/design.md")
    _commit(repo, "edit one, drop one")
    (last,) = reposcan.scan_all()
    assert (last.saved, last.superseded, last.gone) == (1, 1, 1)
    assert sorted(title for _uri, title in _shown(folder)) == titles[:2]


def test_a_secret_in_the_name_of_a_file_is_still_filtered(kb, tmp_path, monkeypatch):
    repo = tmp_path / "tools"
    _init_fixture_repo(repo)
    token = "ghp_" + "0" * 36
    file, text = repo / "docs" / f"{token}.md", "# Oops\n\nSomebody named a file like this."
    file.write_text(text)
    _commit(repo, "oops")
    monkeypatch.setattr(settings, "kb_git_repos", str(repo))

    def scan() -> tuple[int, int, int]:
        (summary,) = reposcan.scan_all()
        return summary.saved, summary.gone, summary.back

    assert [scan() for _day in range(3)] == [(3, 0, 0), (0, 0, 0), (0, 0, 0)]
    shown = [uri for uri, _title in _shown("tools")]
    assert len(shown) == 3 and "tools:README.md" in shown
    file.unlink()
    _commit(repo, "not here")
    assert scan() == (0, 1, 0)
    file.write_text(text)
    _commit(repo, "and back")
    assert scan() == (0, 0, 1)
    assert not any(token in uri for uri in _git_uris())
