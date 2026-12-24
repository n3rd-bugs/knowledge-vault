"""What the KB shows of the repositories on the list, scan after scan (kbcore.doc_revisions)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import db
from kbcore.config import settings
from kbcore.items import set_project
from kbworker import reposcan
from kbworker.reposcan import scan_repo
from tests.test_phase3_reposcan import _commit, _init_bare_git

pytestmark = pytest.mark.usefixtures("kb")


def _write(repo: Path, files: dict[str, str | None]) -> None:
    """Commit these documents; None deletes one."""
    for path, text in files.items():
        if text is None:
            (repo / path).unlink()
        else:
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)
    _commit(repo, "a change")


def _repo(path: Path, files: dict[str, str | None]) -> Path:
    _init_bare_git(path)
    _write(path, files)
    return path


def _listed(monkeypatch, *repos: Path) -> None:
    monkeypatch.setattr(settings, "kb_git_repos", ":".join(map(str, repos)))


def _shown(project: str) -> dict[str, str]:
    """{title: text} of what search can find."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT title, body FROM items WHERE project = %s AND status = 'active'", (project,)
        ).fetchall()
    assert len(rows) == len(dict(rows)), "a document is shown twice"
    return dict(rows)


def test_two_listed_folders_of_one_name_store_nothing_twice(kb, tmp_path, monkeypatch):
    """Each scan found the text of the other repository and took it for a change that was taken
    back, so both stored their own again, every day."""
    one, other = (
        _repo(
            tmp_path / where / "firmware",
            {"README.md": f"The board of {where}.", "docs/setup.md": f"How to flash {where}."},
        )
        for where in ("a", "b")
    )
    _listed(monkeypatch, one, other)
    assert [s.saved for s in reposcan.scan_all()] == [2, 2]
    for _day in range(3):
        assert [s.saved for s in reposcan.scan_all()] == [0, 0]
    assert scan_repo(one).saved == 0, "nor does a scan by hand"

    _write(one, {"README.md": "The new board of a."})
    assert [s.saved for s in reposcan.scan_all()] == [1, 0]
    assert _shown("firmware") == {
        "README.md": "The new board of a.",
        "docs/setup.md": "How to flash b.",
    }


def test_one_repository_that_is_listed_twice_is_followed(kb, tmp_path, monkeypatch):
    repo = _repo(tmp_path / "web", {"README.md": "A shop.", "docs/bus.md": "It has two lines."})
    link = tmp_path / "links" / "web"
    link.parent.mkdir()
    link.symlink_to(repo)
    _listed(monkeypatch, repo, link)
    reposcan.scan_all()
    _write(repo, {"docs/bus.md": None})
    assert sum(s.gone for s in reposcan.scan_all()) == 1
    assert list(_shown("web")) == ["README.md"]


def test_by_hand_the_folder_name_of_a_listed_repository_is_refused(kb, tmp_path, monkeypatch):
    """The next daily scan would hide the documents that only the other one has."""
    listed = _repo(tmp_path / "a" / "api", {"README.md": "The first service."})
    other = _repo(tmp_path / "b" / "api", {"README.md": "The second.", "docs/x.md": "Its bus."})
    _listed(monkeypatch, listed)
    reposcan.scan_all()

    refused = CliRunner().invoke(app, ["ingest-repo", str(other)])
    assert refused.exit_code == 1
    assert str(listed) in refused.output and "Rename the folder" in refused.output
    assert _shown("api") == {"README.md": "The first service."}

    assert scan_repo(listed / ".." / "api").skipped_dupes == 1, "the listed one itself is not"
    # nor is one of another project: the daily scan leaves the documents of that one alone
    set_project("acme", repos=[str(other)])
    assert scan_repo(other).saved == 2
    assert [s.gone for s in reposcan.scan_all()] == [0]
    assert set(_shown("acme")) == {"README.md", "docs/x.md"}
