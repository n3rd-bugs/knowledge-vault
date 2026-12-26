"""What the KB shows of the repositories on the list, scan after scan (kbcore.doc_revisions)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import consolidation, db, embed, review_moot
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable, ExtractionFailed
from kbcore.ingest import ingest
from kbcore.items import archive_item, set_project
from kbcore.supersede import supersede
from kbworker import dedupe, reposcan, watcher
from kbworker.reposcan import scan_repo
from tests.conftest import fake_vector
from tests.test_phase3_reposcan import _commit, _git, _init_bare_git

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


def test_a_folder_of_the_same_name_in_another_project_changes_nothing(kb, tmp_path, monkeypatch):
    """Each project has its own documents, so a change that was taken back is seen there."""
    one, other = (
        _repo(tmp_path / where / "firmware", {"README.md": f"The board of {where}."})
        for where in ("a", "b")
    )
    set_project("acme", repos=[str(one)])
    _listed(monkeypatch, one, other)
    for text in ("It has two lines.", "It has three lines.", "It has two lines."):
        _write(one, {"docs/bus.md": text})
        reposcan.scan_all()
        assert _shown("acme") == {"README.md": "The board of a.", "docs/bus.md": text}
    assert [s.saved for s in reposcan.scan_all()] == [0, 0]
    assert _shown("firmware") == {"README.md": "The board of b."}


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


def test_a_document_that_became_a_link_is_gone(kb, tmp_path, monkeypatch):
    """git has only the link, and the scan does not read those. The old text stayed for ever,
    beside the newer one of the document that the link leads to."""
    repo = _repo(tmp_path / "web", {"README.md": "A shop.", "CLAUDE.md": "Use tabs."})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    _write(repo, {"CLAUDE.md": None, "AGENTS.md": "Use tabs. And run the tests."})
    (repo / "CLAUDE.md").symlink_to("AGENTS.md")
    _commit(repo, "one file for all agents")
    (repo / "README.md").unlink()  # not committed, so git still has this one
    (summary,) = reposcan.scan_all()
    assert (summary.saved, summary.gone) == (1, 1)
    assert _shown("web") == {"README.md": "A shop.", "AGENTS.md": "Use tabs. And run the tests."}


def test_what_cannot_be_looked_at_does_not_stop_the_scan(kb, tmp_path, monkeypatch):
    """A file name from a Mac can be too long for this disk: git lists it, but even a look at it
    is an error. So is one at a repository in a folder that the worker may not enter. Either
    ended the scan of all repositories, and nothing that was deleted anywhere was hidden."""
    odd, web = (
        _repo(tmp_path / name, {"README.md": f"This is {name}.", "docs/old.md": f"A plan: {name}."})
        for name in ("odd", "web")
    )
    _listed(monkeypatch, odd, web)
    reposcan.scan_all()
    for repo in (odd, web):
        _write(repo, {"docs/old.md": None, "docs/new.md": f"The next plan: {repo.name}."})
    blob = reposcan._git(odd, "rev-parse", "HEAD:README.md").strip()
    _git(odd, "update-index", "--add", "--cacheinfo", f"100644,{blob},docs/{'ن' * 130}.md")
    _listed(monkeypatch, tmp_path / ("x" * 300), odd, web)
    assert [(s.errors, s.saved, s.gone) for s in reposcan.scan_all()] == [(1, 1, 1), (0, 1, 1)]
    now = {"README.md": "This is odd.", "docs/new.md": "The next plan: odd."}
    assert _shown("odd") == now

    (odd / "docs").chmod(0)  # what the KB has from there stays
    try:
        assert [s.gone for s in reposcan.scan_all()] == [0, 0]
    finally:
        (odd / "docs").chmod(0o755)
    assert _shown("odd") == now


@pytest.fixture()
def embedder(monkeypatch):
    """The stand-in for the model server: ``embedder["fails"]`` is what it answers with."""
    works, state = embed.embed_texts, {"fails": None}

    def answer(texts, **kw):
        if state["fails"] is not None:
            raise state["fails"]
        return works(texts, **kw)

    monkeypatch.setattr(embed, "embed_texts", answer)
    return state


def test_a_document_that_moved_stays_visible_while_no_embedder_answers(
    kb, tmp_path, monkeypatch, embedder, caplog
):
    """The path is part of what is embedded, so a moved document needs new vectors. The scan hid
    the old path first and could not store the new one: no search found the document."""
    text = "It has two lines."
    repo = _repo(tmp_path / "web", {"README.md": "A shop.", "docs/bus.md": text})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    _write(repo, {"docs/bus.md": None, "docs/hardware/bus.md": text})
    embedder["fails"] = EmbedderUnavailable("no embed host answered")
    for _day in range(2):
        with caplog.at_level("INFO"):
            watcher._run_reposcan()
        assert _shown("web") == {"README.md": "A shop.", "docs/bus.md": text}
    assert "0 docs ingested, 1 not stored" in caplog.text
    embedder["fails"] = None
    (summary,) = reposcan.scan_all()
    assert (summary.saved, summary.gone) == (1, 1)
    assert _shown("web") == {"README.md": "A shop.", "docs/hardware/bus.md": text}


def test_a_document_that_moved_to_another_repository_stays_visible_too(
    kb, tmp_path, monkeypatch, embedder
):
    text = "It has two lines."
    old = _repo(tmp_path / "web", {"README.md": "A shop.", "docs/bus.md": text})
    new = _repo(tmp_path / "hardware", {"README.md": "The boards."})
    away = _repo(tmp_path / "blog", {"README.md": "Old posts.", "docs/post.md": "One."})
    set_project("acme", repos=[str(old), str(new)])
    _listed(monkeypatch, old, new, away)
    reposcan.scan_all()
    _write(old, {"docs/bus.md": None})
    _write(new, {"docs/shop-bus.md": text})
    _write(away, {"docs/post.md": None})
    embedder["fails"] = EmbedderUnavailable("no embed host answered")
    assert [s.gone for s in reposcan.scan_all()] == [0, 0, 1], "another project does not wait"
    with db.connect() as conn:
        query = "SELECT title FROM items WHERE body = %s AND status = 'active'"
        assert conn.execute(query, (text,)).fetchall() == [("docs/bus.md",)]
        embedder["fails"] = None
        assert [s.gone for s in reposcan.scan_all()] == [1, 0, 0]
        assert conn.execute(query, (text,)).fetchall() == [("docs/shop-bus.md",)]


def test_a_document_that_can_never_be_stored_does_not_stop_the_hiding(
    kb, tmp_path, monkeypatch, embedder
):
    repo = _repo(tmp_path / "web", {"README.md": "A shop.", "docs/bus.md": "It has two lines."})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    _write(repo, {"docs/bus.md": None, "docs/bad.md": "The embedder refuses this one."})
    embedder["fails"] = ExtractionFailed("400: input is too long")
    (summary,) = reposcan.scan_all()
    assert (summary.errors, summary.gone) == (1, 1)


def test_a_document_that_can_never_be_stored_does_not_end_the_waiting_either(
    kb, tmp_path, monkeypatch
):
    text = "It has two lines."
    repo = _repo(tmp_path / "web", {"README.md": "A shop.", "docs/bus.md": text})
    _listed(monkeypatch, repo)
    reposcan.scan_all()

    def answer(texts, **_kw):
        raise ExtractionFailed("400") if "bad" in texts[0] else EmbedderUnavailable("no host")

    monkeypatch.setattr(embed, "embed_texts", answer)
    _write(repo, {"docs/bus.md": None, "docs/a-bus.md": text, "docs/bad.md": "Too long."})
    (summary,) = reposcan.scan_all()
    assert (summary.errors, summary.gone) == (2, 0)


def test_a_document_that_returns_with_an_older_text_is_right_the_same_day(
    kb, tmp_path, monkeypatch
):
    first, second = "It has two lines.", "It has three lines."
    repo = _repo(tmp_path / "web", {"README.md": "A shop.", "docs/bus.md": first})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    for text in (second, None, first):
        _write(repo, {"docs/bus.md": text})
        reposcan.scan_all()
        assert _shown("web").get("docs/bus.md") == text
    (quiet,) = reposcan.scan_all()
    assert (quiet.saved, quiet.gone, quiet.back) == (0, 0, 0)


def test_an_older_text_that_is_still_shown_is_not_stored_again(kb, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "kb_auto_supersede_doc_refresh", False)
    repo = _repo(tmp_path / "web", {"docs/bus.md": "It has two lines."})
    _listed(monkeypatch, repo)
    saved = []
    for text in ("It has two lines.", "It has three lines.", "It has two lines."):
        (repo / "docs" / "bus.md").write_text(text)
        saved.append(reposcan.scan_all()[0].saved)
    assert saved == [1, 1, 0]


@pytest.fixture()
def lookalikes(monkeypatch):
    """What a real embedder does for texts that begin alike: two texts with the word "twin" in
    them have nearly the same vector, so the night folds the younger one into the older."""

    def vector(text: str) -> list[float]:
        if "twin" not in text:
            return fake_vector(text)
        pair = zip(fake_vector("twin"), fake_vector(text), strict=True)
        v = [same + 0.05 * own for same, own in pair]
        norm = math.sqrt(sum(x * x for x in v))
        return [x / norm for x in v]

    monkeypatch.setattr(embed, "embed_texts", lambda texts, **kw: [vector(t) for t in texts])


def _document(path: str) -> int:
    with db.connect() as conn:
        return conn.execute("SELECT id FROM items WHERE title = %s", (path,)).fetchone()[0]


def _status(item_id: int) -> str:
    with db.connect() as conn:
        return conn.execute("SELECT status FROM items WHERE id = %s", (item_id,)).fetchone()[0]


BUS, COPY = "A twin: the bus has two lines.", "A twin: the bus has two lines, in Britain three."


@pytest.fixture()
def folded(kb, tmp_path, monkeypatch, lookalikes):
    """A repository with two documents, of which the night folded the younger into the older."""
    repo = _repo(tmp_path / "web", {"docs/bus.md": BUS})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    _write(repo, {"docs/bus-uk.md": COPY})
    reposcan.scan_all()
    assert dedupe._dedupe("web") == 1
    assert _shown("web") == {"docs/bus.md": BUS}
    return repo


def _quiet_days(expected: dict[str, str]) -> None:
    """Two more days without a change in git: nothing is stored, hidden or shown again."""
    for _day in range(2):
        dedupe._dedupe("web")
        assert _shown("web") == expected
        (summary,) = reposcan.scan_all()
        assert (summary.saved, summary.gone, summary.back) == (0, 0, 0)
        assert _shown("web") == expected


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"docs/bus.md": None}, {"docs/bus-uk.md": COPY}),
        (
            {"docs/bus.md": "No bus any more."},
            {"docs/bus.md": "No bus any more.", "docs/bus-uk.md": COPY},
        ),
    ],
    ids=["deleted", "edited"],
)
def test_a_folded_document_is_shown_when_the_other_one_is_gone_or_says_something_else(
    folded, change, expected
):
    """The night had folded it into the other one, and nothing ever showed it again, although
    git still has it."""
    _write(folded, change)
    reposcan.scan_all()
    assert _shown("web") == expected
    _quiet_days(expected)


@pytest.mark.parametrize("where", ["docs/bus.md", "docs/hardware/bus.md"])
def test_an_edit_does_not_give_way_to_an_older_copy(folded, where):
    """The night keeps the older one of two that say the same. If the copy were shown whenever
    the text it was folded into is replaced, the night would hide what was just written."""
    text = "A twin: the bus has two lines. We measured the signal on it."
    _write(folded, {"docs/bus.md": None, "docs/bus-uk.md": COPY, where: text})
    reposcan.scan_all()
    assert _shown("web") == {where: text}
    _quiet_days({where: text})


def test_a_copy_is_shown_again_when_the_other_document_has_another_number(folded):
    """What the one says now does not stand for the other, and git has both. So there is nothing
    to decide either: no row in the review queue."""
    text = "A twin: the bus has two lines. We measured 10 MHz on it."
    _write(folded, {"docs/bus.md": text})
    reposcan.scan_all()
    _quiet_days({"docs/bus.md": text, "docs/bus-uk.md": COPY})
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM review_queue").fetchone() == (0,)


@pytest.mark.parametrize(
    "note",
    [
        {"kind": "session", "trust": "unverified"},  # a model read it out of a transcript
        {"kind": "chat", "type": "report"},
        {"kind": "chat", "project": "acme"},
    ],
    ids=["of a model", "a report", "of another project"],
)
def test_a_document_does_not_give_way_to_a_note(folded, note):
    """Its original is gone. The night would not fold it into one of these, nor does the scan."""
    ingest(**({"project": "web", "type": "note", "title": "The bus", "body": COPY} | note))
    _write(folded, {"docs/bus.md": None})
    reposcan.scan_all()
    assert _shown("web")["docs/bus-uk.md"] == COPY


def test_a_row_of_near_equal_documents_stays_folded(kb, tmp_path, monkeypatch):
    """The third is near the second and the second near the first, so the night folds both into
    the first. That one is visible, and no scan shows the third again to have it folded again."""

    steps = ["one", "two", "three"]

    def vector(text: str) -> list[float]:
        angle = math.radians(12 * next(n for n, step in enumerate(steps) if f"{step}." in text))
        return [math.cos(angle), math.sin(angle), *[0.0] * (len(fake_vector("")) - 2)]

    monkeypatch.setattr(embed, "embed_texts", lambda texts, **kw: [vector(t) for t in texts])
    repo = _repo(tmp_path / "web", {f"docs/{n}.md": f"Up to step {n}." for n in steps})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    dedupe._dedupe("web")
    _quiet_days({"docs/one.md": "Up to step one."})


def test_a_correction_does_not_give_way_to_the_document_it_corrects(
    kb, tmp_path, monkeypatch, lookalikes
):
    note = ingest("web", "decision", "The bus", "A twin: it runs at 8 MHz.")
    repo = _repo(tmp_path / "web", {"docs/bus.md": "A twin: it runs at 8 MHz."})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    dedupe._dedupe("web")
    right = "A twin: it runs at 10 MHz, we measured it."
    correction = supersede(note, new_body=right, reason="wrong")
    reposcan.scan_all()
    _quiet_days({"The bus": right})
    with db.connect() as conn:
        newest = "SELECT dst_id FROM relations WHERE rel = 'derived_from' ORDER BY id DESC LIMIT 1"
        assert conn.execute(newest).fetchone() == (correction,), "kb_trace names what stands for it"


def test_documents_that_moved_before_this_version_are_not_hidden(
    kb, tmp_path, monkeypatch, lookalikes
):
    """Until now nothing was ever hidden, so of a document that moved the old address is visible
    and the new one folded into it. The first scan hides the old one."""
    repo = _repo(tmp_path / "web", {"docs/bus.md": BUS, "README.md": "A shop."})
    scan_repo(repo)
    _write(repo, {"docs/bus.md": None, "docs/hardware/bus.md": BUS})
    scan_repo(repo)
    dedupe._dedupe("web")
    _listed(monkeypatch, repo)
    (first,) = reposcan.scan_all()
    assert (first.saved, first.gone, first.back) == (0, 1, 1)
    _quiet_days({"docs/hardware/bus.md": BUS, "README.md": "A shop."})


def test_a_change_that_was_taken_back_while_the_later_text_was_folded(
    kb, tmp_path, monkeypatch, lookalikes
):
    first = "The clock is slow."
    repo = _repo(tmp_path / "web", {"docs/bus.md": BUS, "docs/clock.md": first})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    _write(repo, {"docs/clock.md": COPY})
    reposcan.scan_all()
    dedupe._dedupe("web")
    assert _shown("web") == {"docs/bus.md": BUS}
    _write(repo, {"docs/clock.md": first})
    reposcan.scan_all()
    _quiet_days({"docs/bus.md": BUS, "docs/clock.md": first})


@pytest.mark.parametrize(
    ("kind", "trust", "returns"),
    [
        ("chat", "verified", True),
        ("chat", "unverified", True),  # kb_save with the token of a machine
        ("file", "verified", True),
        ("session", "verified", True),  # the owner confirmed it
        ("session", "unverified", False),  # a model read it out of a transcript
    ],
)
@pytest.mark.parametrize("edited", [False, True])
def test_a_saved_note_outlives_the_document_it_was_folded_into(
    kb, tmp_path, monkeypatch, lookalikes, kind, trust, returns, edited
):
    repo = _repo(tmp_path / "web", {"adr/0007.md": BUS, "README.md": "A shop."})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    note = ingest("web", "decision", "Two lines", BUS, kind=kind, trust=trust)
    dedupe._dedupe("web")
    assert _status(note) == "duplicate"
    if edited:
        _write(repo, {"adr/0007.md": "Replaced by number 9."})
        reposcan.scan_all()
        assert _status(note) == "duplicate", "the new text of the document stands for it"
    _write(repo, {"adr/0007.md": None})
    reposcan.scan_all()
    assert _status(note) == ("active" if returns else "duplicate")
    _quiet_days({"README.md": "A shop."} | ({"Two lines": BUS} if returns else {}))


def test_a_document_that_was_scanned_by_hand_outlives_its_twin_too(
    kb, tmp_path, monkeypatch, lookalikes
):
    """No daily scan reads its repository, so nothing else would show it again. Only the newest
    text of it comes back, and nothing of the listed repository, where all is deleted."""
    files = {"README.md": "A shop.", "docs/bus.md": BUS, "docs/bus-uk.md": COPY}
    listed = _repo(tmp_path / "web", files)
    by_hand = _repo(tmp_path / "boards", {"docs/bus.md": COPY, "docs/adapter.md": BUS})
    set_project("web", repos=[str(listed), str(by_hand)])
    _listed(monkeypatch, listed)
    reposcan.scan_all()
    scan_repo(by_hand)
    dedupe._dedupe("web")
    with db.connect() as conn:
        uris = "SELECT s.uri FROM items i JOIN sources s ON s.id = i.source_id WHERE i.status = %s"
        assert {uri for (uri,) in conn.execute(uris, ("duplicate",))} == {
            "boards:docs/adapter.md",
            "boards:docs/bus.md",
            "web:docs/bus.md",
        }
        _write(by_hand, {"docs/adapter.md": "Now about fuses."})
        scan_repo(by_hand)
        _write(listed, {"docs/bus.md": None, "docs/bus-uk.md": None})
        for _day in range(2):
            reposcan.scan_all()
            assert sorted(uri for (uri,) in conn.execute(uris, ("active",))) == [
                "boards:docs/adapter.md",
                "boards:docs/bus.md",
                "web:README.md",
            ]


def test_a_note_follows_the_last_document_it_was_folded_into(kb, tmp_path, monkeypatch, lookalikes):
    """The first one is deleted and the scan folds the note into another that says the same. When
    the owner archives that one, the note stays hidden with it."""
    repo = _repo(tmp_path / "web", {"README.md": "A shop.", "docs/bus.md": BUS})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    note = ingest("web", "decision", "Two lines", BUS, kind="chat")
    dedupe._dedupe("web")
    _write(repo, {"docs/bus.md": None, "docs/bus-uk.md": COPY})
    reposcan.scan_all()
    assert _shown("web") == {"README.md": "A shop.", "docs/bus-uk.md": COPY}
    archive_item(_document("docs/bus-uk.md"), reason="noise")
    reposcan.scan_all()
    assert _status(note) == "duplicate"


@pytest.mark.parametrize("in_git", [False, True], ids=["a note", "a document"])
def test_what_the_owner_replaced_or_archived_does_not_come_back(
    kb, tmp_path, monkeypatch, lookalikes, in_git
):
    """A note was wrong and had a copy. The owner corrected it, the night folded the correction
    into the document that says the same, and that one is deleted: only the correction returns."""
    text = "A twin: it has two lines."
    files = {"docs/bus.md": "Three lines.", "README.md": "A shop."}
    repo = _repo(tmp_path / "web", files | ({"docs/old.md": text} if in_git else {}))
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    wrong = _document("docs/old.md") if in_git else ingest("web", "decision", "The bus", text)
    copy = ingest("web", "note", "The bus again", "A twin: it has two lines!")
    archived = ingest("web", "note", "Old", "Another thing.")
    dedupe._dedupe("web")
    assert _status(copy) == "duplicate"
    right = supersede(wrong, new_body="Three lines now.", reason="wrong")
    document = _document("docs/bus.md")
    assert consolidation.mark_duplicate(archived, right)
    assert consolidation.mark_duplicate(right, document)
    archive_item(document, reason="noise")
    reposcan.scan_all()
    assert _status(right) == "duplicate", "the owner archived that text"

    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'active' WHERE id = %s", (document,))
    _write(repo, {"docs/bus.md": None})
    reposcan.scan_all()
    assert (_status(right), _status(archived)) == ("active", "active")
    assert (_status(wrong), _status(copy)) == ("superseded", "duplicate")


def test_a_question_about_a_document_returns_with_it(kb, tmp_path, monkeypatch):
    """The nightly sweep closes a contradiction when one side is hidden, and no scan would ever
    ask about that pair again."""
    repo = _repo(tmp_path / "web", {"docs/bus.md": BUS, "README.md": "A shop."})
    _listed(monkeypatch, repo)
    reposcan.scan_all()
    note = ingest("web", "note", "The bus", "It has five lines.")
    with db.connect() as conn:
        consolidation.record_contradiction(_document("docs/bus.md"), note)
        open_rows = "SELECT count(*) FROM review_queue WHERE NOT resolved"
        _write(repo, {"docs/bus.md": None})
        reposcan.scan_all()
        assert review_moot.close_moot_contradictions() == 1
        _write(repo, {"docs/bus.md": BUS})
        reposcan.scan_all()
        assert conn.execute(open_rows).fetchone()[0] == 1
