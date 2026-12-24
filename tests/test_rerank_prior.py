"""The final order: relevance first, and between equally good answers the confirmed note and
the one of the caller's own project.

The reranker used to cancel both for every result that is served (its window is larger than
any answer), so V4's "ranked slightly lower" and the project boost did nothing.
"""

from __future__ import annotations

import pytest

from kbcore import db, rerank, rerank_prior, search
from kbcore.config import settings
from kbcore.ingest import ingest

GOOD, AS_GOOD, WEAK = 0.9990, 0.9993, 0.00003


class _NoDatabase:
    def execute(self, *_a):
        raise AssertionError("without an advantage nothing has to be looked up")


@pytest.fixture
def notes(kb):
    """A confirmed note of `acme`, an extracted one of `acme`, an extracted one of `globex`."""
    return {
        "confirmed": ingest(
            "acme", "decision", "pump port", "The pump listens on 9090.", trust="verified"
        ),
        "extracted": ingest(
            "acme", "note", "pump port seen", "Port 9090 was open.", trust="unverified"
        ),
        "elsewhere": ingest(
            "globex", "note", "pump port there", "Port 9090 there.", trust="unverified"
        ),
    }


def _order(notes, scores: dict[str, float], boost: str | None = None) -> list[str]:
    ids = [notes[name] for name in scores]
    with db.connect() as conn:
        out = rerank_prior.order(conn, ids, list(scores.values()), boost)
    names = {item_id: name for name, item_id in notes.items()}
    return [names[i] for i in out]


def test_without_an_advantage_relevance_alone_decides_and_nothing_is_looked_up():
    assert rerank_prior.order(_NoDatabase(), [1, 2, 3], [0.2, 0.9, 0.5], "acme") == [2, 3, 1]


def test_equal_scores_keep_the_order_they_came_in():
    assert rerank_prior.order(_NoDatabase(), [7, 8, 9], [0.5, 0.5, 0.5], None) == [7, 8, 9]
    # Beyond the edge of the log-odds the raw relevance still decides.
    assert rerank_prior.order(_NoDatabase(), [7, 8], [1 - 1e-9, 1 - 1e-12], None) == [8, 7]
    assert rerank_prior.order(_NoDatabase(), [7, 8], [0.0, 1e-9], None) == [8, 7]


def test_a_confirmed_note_wins_between_equally_good_answers(notes, monkeypatch):
    scores = {"extracted": AS_GOOD, "confirmed": GOOD}
    assert _order(notes, scores) == ["extracted", "confirmed"]
    monkeypatch.setattr(settings, "kb_rerank_prior_verified", 1.0)
    assert _order(notes, scores) == ["confirmed", "extracted"]


def test_no_advantage_lifts_a_note_that_does_not_fit(notes, monkeypatch):
    monkeypatch.setattr(settings, "kb_rerank_prior_verified", 1.0)
    monkeypatch.setattr(settings, "kb_rerank_prior_project", 1.0)
    scores = {"confirmed": WEAK, "elsewhere": GOOD}
    assert _order(notes, scores, boost="acme") == ["elsewhere", "confirmed"]


@pytest.fixture
def answered(notes):
    """``notes``, and what the owner answered in a dialog: unverified, with his mark."""
    question, said = "Which port has the pump?", "Answer: 9090"
    mark = {"said_by": "owner", "quote": f"Question: {question}\n{said}"}
    his = ingest("acme", "decision", question, said, trust="unverified", meta=mark)
    return {**notes, "his answer": his}


def test_an_answer_of_the_owner_counts_like_a_confirmed_note(answered, monkeypatch):
    scores = {"extracted": AS_GOOD, "his answer": GOOD}
    assert _order(answered, scores) == ["extracted", "his answer"], "0: relevance alone"
    monkeypatch.setattr(settings, "kb_rerank_prior_verified", 1.0)
    assert _order(answered, scores) == ["his answer", "extracted"]
    # Beside a confirmed one, relevance decides again, in both directions.
    for first, second in (("his answer", "confirmed"), ("confirmed", "his answer")):
        assert _order(answered, {second: GOOD, first: AS_GOOD}) == [first, second]


def test_an_answer_of_the_owner_that_does_not_fit_is_not_lifted(answered, monkeypatch):
    monkeypatch.setattr(settings, "kb_rerank_prior_verified", 1.0)
    scores = {"his answer": WEAK, "extracted": GOOD}
    assert _order(answered, scores) == ["extracted", "his answer"]


def test_only_the_mark_of_the_owner_counts(notes, monkeypatch):
    """Neither the words of a text, nor a mark for somebody else."""
    monkeypatch.setattr(settings, "kb_rerank_prior_verified", 1.0)
    words = "The pump port, an answer of the owner: 9090."
    for number, meta in enumerate(({}, {"said_by": "assistant"}, {"said_by": None})):
        note = ingest("acme", "note", f"{words} {number}", words, trust="unverified", meta=meta)
        scores = {"extracted": AS_GOOD, "claims it": GOOD}
        assert _order({**notes, "claims it": note}, scores) == ["extracted", "claims it"], meta


def test_the_own_project_floats_only_for_a_caller_that_names_one(notes, monkeypatch):
    monkeypatch.setattr(settings, "kb_rerank_prior_project", 1.0)
    scores = {"elsewhere": AS_GOOD, "extracted": GOOD}
    assert _order(notes, scores) == ["elsewhere", "extracted"]
    assert _order(notes, scores, boost="acme") == ["extracted", "elsewhere"]
    assert _order(notes, scores, boost="globex") == ["elsewhere", "extracted"]


def test_search_serves_the_order_and_knows_the_callers_project(notes, monkeypatch):
    """Through search() to the hits: the advantage has to survive the re-sort by score."""
    monkeypatch.setattr(settings, "kb_rerank_url", "http://127.0.0.1:9")
    score_of = {"pump port\n": GOOD, "pump port seen": AS_GOOD, "pump port there": AS_GOOD}

    def scores(_query, documents):
        return [
            next(s for title, s in score_of.items() if doc.startswith(title)) for doc in documents
        ]

    monkeypatch.setattr(rerank, "_scores", scores)

    def served(boost=None):
        return [h.item_id for h in search.search("pump port 9090", boost_project=boost, tool=None)]

    assert served()[-1] == notes["confirmed"], "relevance alone puts it last"
    monkeypatch.setattr(settings, "kb_rerank_prior_verified", 1.0)
    assert served()[0] == notes["confirmed"]
    monkeypatch.setattr(settings, "kb_rerank_prior_verified", 0.0)
    monkeypatch.setattr(settings, "kb_rerank_prior_project", 1.0)
    assert served(boost="globex")[0] == notes["elsewhere"]
    assert served(boost="acme")[-1] == notes["elsewhere"]
