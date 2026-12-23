"""The contradiction scan goes round all projects instead of starting at the top every night.

One budget of pairs, 40 on a weekday, and an alphabetical list: the first projects used the
budget up each night, and the last ones were never judged on a weekday.
"""

from __future__ import annotations

import json

import pytest

from kbcore.config import settings
from kbcore.errors import ExtractorUnavailable
from kbworker import contradiction_walk, tail_ops

PROJECTS = ["acme", "globex", "initech", "umbrella"]


@pytest.fixture
def scan(monkeypatch):
    """One night's scan over PROJECTS with a budget of two pairs; every project has two.
    Returns the projects it judged, in order."""
    judged: list[str] = []

    def pairs(project, *_a, limit=None, **_k):
        first = 10 * (PROJECTS.index(project) + 1)
        return [(first, first + 1, 0.9), (first, first + 2, 0.9)][:limit]

    def texts(a_id, b_id):
        judged.append(PROJECTS[a_id // 10 - 1])
        return ("a", "a body"), ("b", "b body")

    monkeypatch.setattr(tail_ops.consolidation, "contradiction_pairs", pairs)
    monkeypatch.setattr(tail_ops.consolidation, "item_pair_texts", texts)
    monkeypatch.setattr(tail_ops.consolidation, "record_pair_judgement", lambda *a: True)
    monkeypatch.setattr(tail_ops.llm, "items_contradict", lambda *a: False)

    def night(projects=PROJECTS, stop=None, cap=2) -> list[str]:
        judged.clear()
        tail_ops._contradictions_all(list(projects), stop, cap=cap)
        return list(dict.fromkeys(judged))

    return night


def test_every_project_gets_its_turn(scan):
    assert [scan() for _ in range(5)] == [
        ["acme"],
        ["globex"],
        ["initech"],
        ["umbrella"],
        ["acme"],
    ]
    assert scan(cap=5) == ["globex", "initech", "umbrella"], "...and one night can take several"
    assert scan(cap=500) == PROJECTS, "it ended with the last one, so it starts at the top"


def test_a_project_that_fails_every_night_does_not_hold_up_the_others(scan, monkeypatch):
    def gone(*_a):
        raise ExtractorUnavailable("the judge is gone")

    monkeypatch.setattr(tail_ops.llm, "items_contradict", gone)
    with pytest.raises(ExtractorUnavailable):
        scan()
    monkeypatch.setattr(tail_ops.llm, "items_contradict", lambda *a: False)
    assert scan() == ["globex"]


def test_a_night_that_reaches_no_project_keeps_the_place(scan):
    assert scan() == ["acme"]
    assert scan(stop=lambda: "deadline") == [] and scan(cap=0) == []
    assert scan() == ["globex"]


def test_the_place_survives_when_its_project_is_gone(scan):
    contradiction_walk.reached("hooli")
    assert scan() == ["initech"]


@pytest.mark.parametrize("content", ["", "[]", '{"project": 7}', '{"at": "today"}'])
def test_an_unreadable_place_means_the_top(scan, content):
    contradiction_walk.reached("globex")
    (settings.kb_state_dir / contradiction_walk.WALK_FILE).write_text(content)
    assert scan() == ["acme"]


def test_a_place_that_cannot_be_written_never_fails_the_scan(scan, tmp_path, monkeypatch):
    blocker = tmp_path / "a file, not a directory"
    blocker.write_text("")
    monkeypatch.setattr(settings, "kb_state_dir", blocker)
    assert scan() == ["acme"]


def test_the_file_is_replaced_whole(scan):
    scan()
    scan()
    left = sorted(p.name for p in settings.kb_state_dir.iterdir())
    assert left == [contradiction_walk.WALK_FILE]
    data = json.loads((settings.kb_state_dir / contradiction_walk.WALK_FILE).read_text())
    assert data["project"] == "globex" and data["at"].endswith("+00:00")
