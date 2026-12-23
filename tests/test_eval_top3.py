"""The search test as the session hooks see it: three hits, and the projects of one group.

``eval_hit_at_3`` / ``eval_mrr_at_3`` come from the ranks of the nightly replay without another
search. The group variant (``KB_EVAL_GROUP_VARIANT``) asks the questions once more with a
machine token's view. Both are report only. Invented questions; real test database, and only
the keyword leg ranks (the fixtures blind the embeddings), so the order is known.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta, timezone

import pytest

from kbcore import db, eval_harness, scope
from kbcore.config import Settings, settings
from kbcore.eval_criteria import CriterionResult
from kbcore.eval_harness import CaseResult
from kbcore.ingest import ingest
from kbcore.supersede import supersede
from kbworker import eval_cases, eval_epoch_lines, eval_group, eval_sentinel, run_report
from kbworker import weekly_render as render

NOW = datetime(2026, 12, 27, 1, 30, tzinfo=timezone(timedelta(hours=5)))
MISSES = {"total": 0, "distinct": 0}


def _case(rank: int | None, passed: bool = True, criterion: str = "expect_substr") -> CaseResult:
    return CaseResult("q", rank, passed, [CriterionResult(criterion, passed, "")])


# --- hit@3 and MRR@3 ----------------------------------------------------------------------


def test_the_first_three_are_counted_from_the_ranks_that_are_there():
    results = [
        _case(1),
        _case(3),
        _case(4),  # in the five, not in the three
        _case(None, passed=False),
        _case(None, criterion="forbid_item_id"),  # names no answer: a hit, but not in the MRR
        _case(2, passed=False),  # found, but a forbidden item stood beside it
    ]
    assert eval_cases.window_scores(results, 3) == (3 / 6, (1 + 1 / 3 + 1 / 2) / 5)
    assert eval_cases.top3_keys(results) == {"eval_hit_at_3": 0.5, "eval_mrr_at_3": 0.3667}
    assert eval_cases.top3_keys([("a stub", 1)]) == {} == eval_cases.top3_keys([])


def _blinded(project: str, title: str, body: str) -> int:
    item = ingest(project, "note", title, body, uri=f"{project}:{title}")
    with db.transaction() as conn:
        conn.execute("UPDATE chunks SET embedding = NULL WHERE item_id = %s", (item,))
    return item


def _pump_notes(*projects: str) -> list[int]:
    """One note per project. The later ones say "pump" less, so they rank in this order."""
    return [
        _blinded(project, f"Pump note {n}", "pump " * (len(projects) - n) + f"valve{n} " * 3)
        for n, project in enumerate(projects)
    ]


def _run(monkeypatch, golden: list[dict]) -> dict:
    monkeypatch.setattr(eval_harness, "load_golden", lambda golden_path=None: golden)
    counts: dict = {}
    eval_sentinel.run_sentinel(counts)
    assert counts["eval_status"] == "ok"
    return counts


def test_the_nightly_replay_reports_both_without_another_search(kb, monkeypatch):
    ids = _pump_notes("acme", "acme", "acme", "acme", "acme")
    searches: list[str] = []
    real = eval_harness.search

    def counted(query, **kw):
        searches.append(query)
        return real(query, **kw)

    monkeypatch.setattr(eval_harness, "search", counted)
    monkeypatch.setattr(eval_sentinel, "TRUST_METRIC_ENABLED", False)
    first, fourth = {"q": "pump", "expect_item_id": ids[0]}, {"q": "pump", "expect_item_id": ids[3]}
    counts = _run(monkeypatch, [first, fourth])

    assert counts["eval_case_ranks"] == {"pump": 1, "pump #2": 4}, "fixture: ranks 1 and 4"
    assert (counts["eval_hit_at_5"], counts["eval_mrr"]) == (1.0, 0.625)
    assert (counts["eval_hit_at_3"], counts["eval_mrr_at_3"]) == (0.5, 0.5)
    assert len(searches) == 2
    results, hit, mrr = eval_harness.evaluate(golden=[first, fourth])
    assert eval_cases.window_scores(results, eval_harness.K) == (hit, mrr), "one definition"


def test_the_figures_stay_out_of_the_searchable_report_body(kb):
    counts = {"eval_mrr": 0.9, "eval_hit_at_3": 0.5, "eval_mrr_at_3": 0.4, "eval_group_skipped": 3}
    report = run_report._write_report(dict(counts))
    with db.connect() as conn:
        read = conn.execute("SELECT body, meta FROM items WHERE id = %s", (report,))
        body, meta = read.fetchone()
    assert body.splitlines()[2:] == ["- eval_mrr: 0.9"]
    assert {key: meta[key] for key in counts} == counts


def _night(day: int, **meta) -> tuple[datetime, dict]:
    ok = {"eval_status": "ok", "eval_hit_at_5": 1.0, "eval_mrr": 0.9, "eval_golden_hash": "e" * 12}
    return datetime(2026, 12, day, 21, tzinfo=UTC), {**ok, **meta}


def test_the_weekly_shows_them_beside_hit_at_5():
    def line(nights: list) -> str:
        push = render._push_lines(NOW, nights, MISSES, [], 0, None, 1, tz=UTC)
        return next(ln for ln in push if ln.startswith("eval hit@5"))

    nights = [_night(24, eval_hit_at_3=0.95, eval_mrr_at_3=0.89), _night(25)]
    assert line(nights) == "eval hit@5: 1.000 -> 1.000, hit@3: 0.950, mrr@3: 0.890"
    nights[1][1].update(eval_hit_at_3=0.9, eval_mrr_at_3=0.88)
    assert line(nights).endswith(", hit@3: 0.950 -> 0.900, mrr@3: 0.890 -> 0.880")
    nights[1][1]["eval_rerank_tally"] = {"active": 1, "fallback": 2}  # not a clean night
    assert line(nights) == "eval hit@5: 1.000, hit@3: 0.950, mrr@3: 0.890"
    assert line([_night(24)]) == "eval hit@5: 1.000", "reports from before the figures"
    assert eval_epoch_lines.top3_suffix([]) == ""


# --- the group variant --------------------------------------------------------------------


@pytest.fixture()
def groups(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_project_groups", "acme=acme-api,acme-web;globex=gx-a,gx-b")
    monkeypatch.setattr(settings, "kb_eval_group_variant", True)


def test_it_searches_like_a_session_of_the_answers_project(groups, monkeypatch):
    """The answer is fifth for the owner. A session of its project does not see gx-a, and its
    own notes are favoured, so the answer comes first."""
    ids = _pump_notes("gx-a", "gx-a", "acme-web", "acme-web", "acme-api")
    seen: list[tuple] = []
    real = eval_harness.search

    def spy(query, **kw):
        who = scope.current()
        seen.append((who.is_owner, sorted(who.read_projects), kw["k"], kw.get("boost_project")))
        assert kw["tool"] is None, "the test is no use of an item"
        return real(query, **kw)

    monkeypatch.setattr(eval_harness, "search", spy)
    counts = _run(monkeypatch, [{"q": "pump", "expect_item_id": ids[4]}])

    assert seen == [(True, [], 5, None), (False, ["acme-api", "acme-web"], 3, "acme-api")]
    assert counts["eval_case_ranks"] == {"pump": 5} and counts["eval_hit_at_3"] == 0.0
    assert (counts["eval_group_hit_at_3"], counts["eval_group_mrr"]) == (1.0, 1.0)
    assert (counts["eval_group_status"], counts["eval_group_skipped"]) == ("ok", 0)
    assert scope.current().is_owner, "the view ends with the question"


def test_it_asks_from_the_project_that_holds_the_answer(groups, monkeypatch):
    """Not from the project of the first hit, nor from that of a pinned item whose replacement is
    filed elsewhere: a session there does not see the answer at all."""
    other, answer = _pump_notes("gx-a", "acme-api")
    counts = _run(monkeypatch, [{"q": "pump", "expect_substr": ["valve1"]}])
    assert counts["eval_case_ranks"] == {"pump": 2}, "fixture: another project's note is first"
    assert (counts["eval_group_hit_at_3"], counts["eval_group_mrr"]) == (1.0, 1.0)

    supersede(other, new_item_id=answer, reason="filed under the right project")
    counts = _run(monkeypatch, [{"q": "pump", "expect_item_id": other}])
    assert counts["eval_chain_resolved"] == 1
    assert (counts["eval_group_hit_at_3"], counts["eval_group_mrr"]) == (1.0, 1.0)


def test_siblings_that_crowd_an_answer_out_show_in_the_figures(groups, monkeypatch):
    """Three sibling notes match by words and by meaning, the answer by words only: the boost for
    the own project does not make up for that."""
    answer = _blinded("acme-api", "Pump", "a pump, once, among many other filler words here")
    for n in range(3):
        ingest("acme-web", "note", f"Pump pump {n}", "pump pump pump pump", uri=f"crowd:{n}")
    counts = _run(monkeypatch, [{"q": "pump", "expect_item_id": answer}])
    assert counts["eval_case_ranks"] == {"pump": 4}
    assert (counts["eval_group_hit_at_3"], counts["eval_group_mrr"]) == (0.0, 0.0)


def test_questions_without_a_group_are_skipped_and_counted(groups, monkeypatch):
    grouped, alone = _pump_notes("acme-api", "loner")
    golden = [
        {"q": "pump", "expect_substr": ["valve0"]},  # home: tonight's first match
        {"q": "pump", "expect_item_id_raw": grouped},
        {"q": "pump", "expect_item_id": alone},  # its project is in no group
        {"q": "pump", "expect_item_id": 999_999},  # no such item
        {"q": "pump", "expect_substr": ["no such words"]},  # nothing answered it
        {"q": "pump", "forbid_item_id": 999_999},  # names no answer
    ]
    counts = _run(monkeypatch, golden)
    assert counts["eval_group_skipped"] == 4 and counts["eval_group_hit_at_3"] == 1.0
    keys = {key: value for key, value in counts.items() if key.startswith("eval_group_")}
    assert set(keys) == {
        "eval_group_status",
        "eval_group_skipped",
        "eval_group_hit_at_3",
        "eval_group_mrr",
    }
    assert "pump" not in json.dumps(keys), "figures only"
    monkeypatch.setattr(settings, "kb_project_groups", "")
    counts = _run(monkeypatch, golden)
    assert counts["eval_group_skipped"] == 6 and "eval_group_hit_at_3" not in counts, "no false 0"
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM access_log").fetchone() == (0,)


def test_it_is_off_by_default_and_a_broken_one_costs_only_itself(groups, monkeypatch, caplog):
    assert Settings.model_fields["kb_eval_group_variant"].default is False
    (item,) = _pump_notes("acme-api")
    golden = [{"q": "pump", "expect_item_id": item}]
    monkeypatch.setattr(settings, "kb_project_groups", "not a group map")
    with caplog.at_level(logging.ERROR):
        counts = _run(monkeypatch, golden)
    assert counts["eval_group_status"] == "error" and "eval_group_skipped" not in counts
    assert counts["eval_hit_at_5"] == 1.0

    monkeypatch.setattr(settings, "kb_eval_group_variant", False)
    monkeypatch.setattr(eval_group, "group_variant", lambda *_a: pytest.fail("it is switched off"))
    assert not [key for key in _run(monkeypatch, golden) if key.startswith("eval_group_")]
