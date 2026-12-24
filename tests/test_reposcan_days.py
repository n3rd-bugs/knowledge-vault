"""Many days of random changes in git, with the nights between them: after every scan the KB
shows what git has (PLAN.md §7.5). The rules are checked from the tables, by code of its own."""

from __future__ import annotations

import math
import random
import re
import subprocess
from collections import Counter
from pathlib import Path
from typing import NamedTuple

import pytest

from kbcore import db, embed
from kbcore.config import settings
from kbcore.doc_revisions import GONE
from kbcore.errors import EmbedderUnavailable
from kbcore.ingest import ingest
from kbcore.items import archive_item, set_project
from kbcore.supersede import supersede
from kbworker import reposcan
from kbworker.dedupe import dedupe_all
from kbworker.tail_ops import _doc_refresh
from tests.conftest import fake_vector

pytestmark = pytest.mark.usefixtures("kb")

CHANGES = ("write", "edit", "copy", "move", "delete", "restore", "undo")
PATHS = ("README.md", "docs/a.md", "docs/b.md", "adr/1.md")
REPOS = {"web": "acme", "app": "acme", "lib": "lib"}  # and their projects


def subject(text: str) -> str:
    """The night takes two texts about one part for the same."""
    return re.search(r"Part \d+", text)[0]


class Item(NamedTuple):
    project: str
    kind: str
    uri: str
    trust: str
    status: str
    body: str
    heirs: set[int]  # what it was folded into, or replaced by
    reason: str | None  # why it was archived


class World:
    """The repositories, what the model server does today, and every note the KB ever had."""

    def __init__(self, seed: int, folder: Path, monkeypatch) -> None:
        self.random = random.Random(seed)
        self.folder = folder
        self.tree: dict[tuple[str, str], str] = {}  # (repo, path): text
        self.past: list[tuple[str, str, str]] = []  # what stood where, once
        self.embedder_works = True
        self.items: dict[int, Item] = {}
        self.notes: set[int] = set()  # saved by somebody
        self.seen: Counter[str] = Counter()  # what happened to them
        for repo in REPOS:
            subprocess.run(["git", "init", "-q", str(folder / repo)], check=True)
        set_project("acme", repos=[str(folder / "web"), str(folder / "app")])
        monkeypatch.setattr(settings, "kb_git_repos", ":".join(str(folder / r) for r in REPOS))
        monkeypatch.setattr(embed, "embed_texts", self.vectors)
        self.read()

    def vectors(self, texts: list[str], **_kw) -> list[list[float]]:
        if not self.embedder_works:
            raise EmbedderUnavailable("no embed host answered")
        out = []
        for text in texts:
            pair = zip(fake_vector(subject(text)), fake_vector(text), strict=True)
            v = [same + 0.05 * own for same, own in pair]
            norm = math.sqrt(sum(x * x for x in v))
            out.append([x / norm for x in v])
        return out

    def text(self) -> str:
        return f"Part {self.random.randrange(10**6)}, as planned."

    def word(self) -> str:
        """No number, because the night leaves a confirmed note alone that has another one."""
        return "".join(self.random.choices("abcdefgh", k=9))

    # --- a day

    def change_git(self) -> None:
        pick = self.random.choice
        place = (pick(list(REPOS)), pick(PATHS))
        if not self.tree:
            self.tree[place] = self.text()
        source = pick(sorted(self.tree))
        text = self.tree[source]
        self.past.append((*source, text))
        match pick(CHANGES):
            case "write":
                self.tree[place] = self.text()
            case "edit":
                self.tree[source] = f"{subject(text)}, changed: {self.word()}."
            case "copy":
                self.tree[place] = text
            case "move":
                del self.tree[source]
                self.tree[place] = text
            case "delete":
                del self.tree[source]
            case "restore" if gone := [old for old in self.past if old[:2] not in self.tree]:
                self.tree[gone[-1][:2]] = gone[-1][2]
            case "undo":
                repo, path, before = pick(self.past)
                self.tree[repo, path] = before

    def write_git(self) -> None:
        for repo in REPOS:
            for path in PATHS:
                file = self.folder / repo / path
                file.parent.mkdir(exist_ok=True)
                if (repo, path) in self.tree:
                    file.write_text(self.tree[repo, path])
                else:
                    file.unlink(missing_ok=True)
            subprocess.run(["git", "-C", str(self.folder / repo), "add", "-A"], check=True)

    def people(self) -> None:
        """Somebody saves a note, a model reads one out of a session, the owner corrects one or
        archives something."""
        visible = [id_ for id_, item in self.items.items() if item.status == "active"]
        project = self.random.choice(sorted(set(REPOS.values())))
        texts = [self.items[id_].body for id_ in visible if self.items[id_].project == project]
        text = f"{self.random.choice(texts or [self.text()])} So we said."
        match self.random.choice(["save", "save", "model", "correct", "archive", ""]):
            case "save":
                trust = self.random.choice(["verified", "unverified"])
                if new := ingest(project, "note", text[:20], text, kind="chat", trust=trust):
                    self.notes.add(new)
            case "model":
                ingest(project, "note", text[:20], text, kind="session", trust="unverified")
            case "correct" if mine := [id_ for id_ in visible if id_ in self.notes]:
                old = self.random.choice(mine)
                body = f"{self.items[old].body} Better: {self.word()}."
                self.notes.add(supersede(old, new_body=body, reason="wrong"))
            case "archive" if visible:
                archive_item(self.random.choice(visible), reason="noise")

    # --- the checks

    def read(self) -> None:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT i.id, i.project, s.kind, s.uri, s.trust, i.status, i.body, "
                "array_remove(array_append(ARRAY(SELECT dst_id FROM relations r "
                "  WHERE r.src_id = i.id AND r.rel = 'derived_from'), i.superseded_by), NULL), "
                "i.meta->'archived'->>'reason' "
                "FROM items i JOIN sources s ON s.id = i.source_id ORDER BY i.id"
            ).fetchall()
        now = {id_: Item(*rest[:-2], set(rest[-2]), rest[-1]) for id_, *rest in rows}
        for id_, before in self.items.items():
            assert now[id_].body == before.body, "no note is deleted or rewritten"
            if (before.kind, before.trust) == ("session", "unverified"):
                assert (before.status, now[id_].status) != ("duplicate", "active")
            was, is_ = (item.reason or item.status for item in (before, now[id_]))
            if was != is_:
                self.seen[f"{'note' if id_ in self.notes else before.kind}: {was} > {is_}"] += 1
            if now[id_].status == "duplicate":
                same = {subject(now[heir].body) for heir in now[id_].heirs}
                assert same == {subject(before.body)}, "folded into something else"
        self.items = now

    def leads_to(self, id_: int, through: set[str]) -> set[str]:
        """Where a hidden note leads, over others in one of these states: the states there."""
        ends, seen, todo = set(), {id_}, [id_]
        while todo:
            item = self.items[todo.pop()]
            if item.status in through:
                todo += item.heirs - seen
                seen |= item.heirs
            else:
                ends.add(item.reason or item.status)
        return ends

    def revisions(self, repo: str, path: str) -> list[int]:
        address = (REPOS[repo], "git", f"{repo}:{path}")
        return sorted(id_ for id_, item in self.items.items() if item[:3] == address)

    def scan(self) -> list[reposcan.RepoScanSummary]:
        new = [
            (repo, path)
            for (repo, path), text in self.tree.items()
            if not (known := self.revisions(repo, path)) or self.items[known[-1]].body != text
        ]
        summaries = reposcan.scan_all()
        self.read()
        failed = {place for place in new if self.newest(*place) != self.tree[place]}
        assert sum(s.saved for s in summaries) == len(new) - len(failed), "stored only what is new"
        assert sum(s.errors for s in summaries) == len(failed)
        assert not (failed and self.embedder_works)
        waiting = {REPOS[repo] for repo, _path in failed}
        assert not any(s.gone for s in summaries if s.project in waiting)

        for repo, project in REPOS.items():
            has_documents = any(place[0] == repo for place in self.tree)
            for path in PATHS:
                known = self.revisions(repo, path)
                shown = [id_ for id_ in known if self.items[id_].status == "active"]
                if (repo, path) not in self.tree:
                    if has_documents and project not in waiting:
                        assert not shown, "git does not have it any more"
                    continue
                if not known:
                    assert (repo, path) in failed
                    continue
                last = self.items[known[-1]]
                if last.status == "archived":
                    assert last.reason == "noise", "only the owner can hide what git has"
                elif last.status == "duplicate":
                    assert "active" in self.leads_to(known[-1], {"duplicate"}), "nobody sees it"
                    assert not shown
                else:
                    assert shown == [known[-1]], "the last text, and only that one"
        for id_ in self.notes:
            ends = self.leads_to(id_, {"duplicate", "superseded"})
            assert ends & {"active", "noise"}, "a note that somebody saved has vanished"
        return summaries

    def newest(self, repo: str, path: str) -> str | None:
        known = self.revisions(repo, path)
        return self.items[known[-1]].body if known else None

    def night(self) -> None:
        projects = sorted(set(REPOS.values()))
        _doc_refresh(projects)
        dedupe_all(projects)
        self.read()


def play(world: World, days: int) -> None:
    for _day in range(days):
        for _ in range(world.random.randrange(8)):
            world.change_git()
        world.write_git()
        for _ in range(2):
            world.people()
            world.read()
        if world.random.random() < 0.2:
            by_hand = world.random.choice(list(REPOS))
            assert reposcan.scan_repo(world.folder / by_hand).gone == 0
            world.read()
        world.embedder_works = world.random.random() > 0.25
        world.scan()
        if world.random.random() < 0.8:
            world.night()
        if world.embedder_works and world.random.random() < 0.5:
            quiet = world.scan()
            assert [(s.saved, s.gone, s.back) for s in quiet] == [(0, 0, 0)] * len(quiet)
        world.embedder_works = True


@pytest.mark.parametrize("seed", [20, 61, 95])
def test_after_every_scan_the_kb_shows_what_git_has(kb, tmp_path, monkeypatch, seed):
    world = World(seed, tmp_path, monkeypatch)
    play(world, days=10)
    rare = {
        f"git: active > {GONE}",
        f"git: {GONE} > active",
        "git: duplicate > active",
        "note: duplicate > active",
    }
    assert rare <= set(world.seen), "too little happened in these days: take another seed"
