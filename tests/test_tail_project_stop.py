"""Project scans stand down before issuing the next candidate query."""

import logging

import pytest

from kbworker import dedupe, tail_ops


@pytest.mark.parametrize("stop_first", [False, True])
def test_dedupe_stops_before_project_query(monkeypatch, caplog, stop_first):
    scanned = []
    monkeypatch.setattr(
        dedupe.consolidation,
        "duplicate_pairs",
        lambda project, threshold: scanned.append(project) or [],
    )
    projects = ["acme", "example", "sample"]
    tail_ops._STOP_LOG.clear()
    with caplog.at_level(logging.WARNING):
        assert (
            dedupe.dedupe_all(projects, lambda: "deadline" if stop_first or scanned else None) == 0
        )
    assert scanned == ([] if stop_first else ["acme"])
    deferred = projects[len(scanned) :]
    assert tail_ops._STOP_LOG["duplicates_projects_deferred"] == {
        "reason": "deadline",
        "deferred": len(deferred),
    }
    assert all(name in caplog.text for name in deferred)


@pytest.mark.parametrize("stop_first", [False, True])
def test_contradictions_stop_before_project_query(monkeypatch, caplog, stop_first):
    scanned = []
    monkeypatch.setattr(tail_ops.contradiction_blanks, "load", lambda: {})
    monkeypatch.setattr(
        tail_ops.contradiction_blanks, "select", lambda blanks, pairs, cap: (pairs, 0)
    )
    monkeypatch.setattr(
        tail_ops.consolidation,
        "contradiction_pairs",
        lambda project, *args, **kwargs: scanned.append(project) or [],
    )
    projects = ["acme", "example", "sample"]
    tail_ops._STOP_LOG.clear()
    with caplog.at_level(logging.WARNING):
        assert (
            tail_ops._contradictions_all(
                projects, lambda: "deadline" if stop_first or scanned else None, cap=40
            )
            == 0
        )
    assert scanned == ([] if stop_first else ["acme"])
    deferred = projects[len(scanned) :]
    assert tail_ops._STOP_LOG["contradiction_projects_deferred"] == {
        "reason": "deadline",
        "deferred": len(deferred),
    }
    assert all(name in caplog.text for name in deferred)


def test_an_explicit_run_without_a_stop_guard_scans_every_project(monkeypatch):
    scanned = []
    monkeypatch.setattr(
        dedupe.consolidation,
        "duplicate_pairs",
        lambda project, threshold: scanned.append(project) or [],
    )
    assert dedupe.dedupe_all(["acme", "example"], None) == 0
    assert scanned == ["acme", "example"]
