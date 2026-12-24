"""KB_JUDGE_QUICK: short questions instead of a long one for a note that only an additional model
found (kbworker.judging). Without it the tests of test_ensemble.py hold as they are."""

from __future__ import annotations

from typing import get_args

import pytest
from pydantic import ValidationError

from kbcore import llm
from kbcore.config import settings
from kbcore.config_llm import LLMSettings
from kbcore.errors import ExtractionFailed, ExtractorUnavailable
from kbworker import ensemble, judging
from kbworker.judging import EnsemblePlan, Judgement


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(settings, "kb_judge_quick", "differs,facts")


def _plan(name: str, titles: str, *, judge: str = "prime", fail_closed: bool = True):
    """A job whose notes (one word each) all wait for ``judge``."""
    entries = [
        {
            "rep": {"item": {"title": t, "body": f"body of {t}"}, "model": "extra", "repair": None},
            "found_by": ["extra"],
            "survives": True,
            "verified_by": "primary-source",
        }
        for t in titles.split()
    ]
    return EnsemblePlan(
        text=f"text of {name}",
        primary="prime",
        plan=entries,
        pending=[Judgement(e, judge, fail_closed) for e in entries],
        partial={"candidates": {}, "usable": {}},
    )


def _judge(monkeypatch, *, no=(), raises=None) -> list[tuple[str, str, str]]:
    """Stand-ins for all questions. ``no``: (question, title) pairs that get a no; ``raises``:
    such a pair -> exception. Returns the calls (question, title, model)."""
    calls: list[tuple[str, str, str]] = []

    def answer(question, title, body, transcript, *, judge_model=None, keep_alive=None):
        calls.append((question, title, judge_model))
        assert body == f"body of {title}" and transcript.startswith("text of ")
        assert keep_alive == settings.kb_drain_phase_keep_alive
        if error := (raises or {}).get((question, title)):
            raise error
        return {"supported": (question, title) not in no, "reason": "test"}

    monkeypatch.setattr(settings, "kb_llm_keep_alive", settings.kb_drain_phase_keep_alive)
    monkeypatch.setattr(llm, "quick_check", answer)
    monkeypatch.setattr(llm, "verify_item", lambda *a, **kw: answer("supported", *a, **kw))
    return calls


def _labels(plan: EnsemblePlan) -> dict[str, str]:
    report = ensemble.finish_ensemble(plan)
    return {
        s["item"]["title"]: s["extraction_pipeline"]["verified_by"] for s in report["survivors"]
    }


def test_a_job_is_asked_every_first_question_before_a_second_one(monkeypatch):
    """The model keeps the transcript it has read only while the question in front of it stays."""
    calls = _judge(monkeypatch)
    plans = [_plan("one", "a b"), _plan("two", "c")]
    judging.judge_cohort(plans)
    assert calls == [
        ("differs", "a", "prime"),
        ("differs", "b", "prime"),
        ("facts", "a", "prime"),
        ("facts", "b", "prime"),
        ("differs", "c", "prime"),
        ("facts", "c", "prime"),
    ]
    assert _labels(plans[0]) == {"a": "primary-judge", "b": "primary-judge"}


def test_a_note_is_kept_only_if_both_answers_let_it_through(monkeypatch):
    no = {("differs", "b"), ("differs", "d"), ("facts", "c"), ("facts", "d")}
    calls = _judge(monkeypatch, no=no)
    plan = _plan("one", "a b c d")
    judging.judge_cohort([plan])
    assert _labels(plan) == {"a": "primary-judge"}
    report = ensemble.finish_ensemble(plan)
    assert (report["rejected_reps"], report["no_verdict_reps"], report["judge_errors"]) == (3, 0, 0)
    assert [t for question, t, _ in calls if question == "facts"] == ["a", "c"], (
        "a difference settles it: no second question"
    )


@pytest.mark.parametrize("silent", ["differs", "facts"])
def test_without_a_verdict_the_note_is_not_kept_and_no_neighbour_is_touched(monkeypatch, silent):
    calls = _judge(monkeypatch, raises={(silent, "a"): ExtractionFailed("no JSON (test)")})
    plan = _plan("one", "a b")
    judging.judge_cohort([plan])
    assert _labels(plan) == {"b": "primary-judge"}
    report = ensemble.finish_ensemble(plan)
    assert (report["rejected_reps"], report["no_verdict_reps"], report["judge_errors"]) == (0, 1, 1)
    assert (("facts", "a") in {c[:2] for c in calls}) == (silent == "facts")


@pytest.mark.parametrize(
    ("dies_at", "refused", "open_in_two"),
    [
        (("differs", "d"), (), "c d e"),
        (("facts", "d"), (), "d e"),
        (("facts", "c"), {("differs", "d")}, "c e"),
    ],
)
def test_a_judge_that_goes_dark_leaves_each_open_note_undecided_once(
    monkeypatch, dies_at, refused, open_in_two
):
    """Fail-closed: a yes to the first question alone stores nothing. What was decided before
    stands, and the jobs with an open note wait for the next night."""
    gone = ExtractorUnavailable("connection refused (test)")
    _judge(monkeypatch, no=refused, raises={dies_at: gone})
    plans = [_plan("one", "a b"), _plan("two", "c d e"), _plan("three", "f")]
    judging.judge_cohort(plans)
    assert _labels(plans[0]) == {"a": "primary-judge", "b": "primary-judge"}
    names = [sorted(j.entry["rep"]["item"]["title"] for j in p.undecided) for p in plans]
    assert names == [[], open_in_two.split(), ["f"]]
    assert [p.judge_errors for p in plans] == [0, len(names[1]), 1]
    for plan in plans[1:]:
        with pytest.raises(ExtractorUnavailable, match="prime"):
            ensemble.finish_ensemble(plan)


@pytest.mark.parametrize("judge", ["second", "prime"])
def test_the_second_judge_keeps_its_one_question(monkeypatch, judge):
    """Its no is a mark for the triage and never costs a note, also with both seats on one model."""
    calls = _judge(monkeypatch, no={("supported", "p"), ("differs", "p"), ("differs", "x")})
    plan, checks = _plan("one", "p", judge=judge, fail_closed=False), _plan("one", "x y")
    plan.plan += checks.plan
    plan.pending += checks.pending
    judging.judge_cohort([plan])
    assert _labels(plan) == {"p": "secondary-judge-failed", "y": "primary-judge"}
    assert [c for c in calls if c[1] == "p"] == [("supported", "p", judge)]


def test_with_one_short_question_its_answer_decides(monkeypatch):
    monkeypatch.setattr(settings, "kb_judge_quick", "differs")
    calls = _judge(monkeypatch, no={("differs", "b"), ("facts", "a")})
    plans = [_plan("one", "a b"), _plan("two", "c")]
    judging.judge_cohort(plans)
    assert calls == [("differs", title, "prime") for title in "abc"]
    assert [_labels(plan) for plan in plans] == [{"a": "primary-judge"}, {"c": "primary-judge"}]


def test_the_setting_names_questions_that_exist():
    allowed = get_args(LLMSettings.model_fields["kb_judge_quick"].annotation)
    names = {name for value in allowed for name in value.split(",")} - {""}
    assert names == set(llm.QUICK_CHECKS)
    with pytest.raises(ValidationError):
        LLMSettings(kb_judge_quick="true")


def test_switched_off_there_is_one_question_as_before(monkeypatch):
    monkeypatch.setattr(settings, "kb_judge_quick", "")
    calls = _judge(monkeypatch, no={("differs", "a"), ("facts", "a")})
    plan = _plan("one", "a b")
    judging.judge_cohort([plan])
    assert calls == [("supported", "a", "prime"), ("supported", "b", "prime")]
    assert _labels(plan) == {"a": "primary-judge", "b": "primary-judge"}
