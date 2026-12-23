"""`make eval` (eval/run_eval.py): what one change to the search did, without the private words.

One answer slipping a rank must show, so the figures have four decimals and ``--compare`` lists
the cases that changed. A case is shown by its number; the questions and the words that were looked
for appear only with ``--text``. Invented questions, real test database.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx
import pytest

from kbcore import db, eval_epoch, eval_harness, rerank
from kbcore.config import settings
from kbcore.ingest import ingest
from kbworker import eval_sentinel, run_report

pytestmark = pytest.mark.usefixtures("kb")

_SPEC = importlib.util.spec_from_file_location(
    "run_eval", Path(__file__).resolve().parents[1] / "eval" / "run_eval.py"
)
run_eval = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(run_eval)

GOLDEN = """
- q: "globex pump"
  expect_substr: ["valve0"]
- q: "globex pump"
  expect_substr: ["valve1"]
- q: "globex pump"
  expect_substr: ["zanzibar"]
- q: "globex pump"
  forbid_item_id: 999999
"""
PRIVATE = ("globex", "pump", "valve", "zanzibar")


def _by_words_only(item: int) -> None:
    """Without embeddings only the keyword leg ranks, so the order is known."""
    with db.transaction() as conn:
        conn.execute("UPDATE chunks SET embedding = NULL WHERE item_id = %s", (item,))


@pytest.fixture()
def golden(tmp_path, monkeypatch):
    path = tmp_path / "golden.yaml"
    path.write_text(GOLDEN, encoding="utf-8")
    monkeypatch.setattr(eval_harness, "GOLDEN_PATH", path)
    for n, trust in enumerate(("verified", "unverified")):  # valve0 ranks before valve1
        body = "globex pump " * (3 - n) + f"valve{n}"
        _by_words_only(ingest("acme", "note", f"Note {n}", body, uri=f"n:{n}", trust=trust))
    return path


def _run(capsys, *args: str) -> tuple[int, list[str]]:
    code = run_eval.main(list(args))
    shown = capsys.readouterr()
    if "--text" not in args:
        assert not [word for word in PRIVATE if word in shown.out + shown.err]
    return code, shown.out.splitlines()


def test_every_case_is_shown_by_number_and_the_figures_are_exact(golden, capsys):
    code, lines = _run(capsys)
    assert code == 0
    assert lines[:5] == [
        "case  rank  status",
        "   1  1     ok",
        "   2  2     ok",
        "   3  MISS  FAIL (expect_substr)",
        "   4  -     ok",
    ]
    assert lines[6:] == [
        f"eval epoch {eval_epoch.golden_hash()}   queries: 4",
        "hit@5: 0.7500   MRR: 0.5000",
        "rerank: active 0 / fallback 0 / off 4",
        "top 5: 4 of 8 hits are verified",
    ]


def test_text_prints_the_questions_and_what_was_looked_for(golden, capsys):
    _code, lines = _run(capsys, "--text")
    assert lines[1] == "   1  1     ok  globex pump"
    assert "FAIL (expect_substr: CONTENT-ABSENT" in lines[3] and "zanzibar" in lines[3]


def _nightly(monkeypatch, **changed) -> None:
    """A night's report as the nightly pass writes it, with some of its keys replaced."""
    counts: dict = {}
    eval_sentinel.run_sentinel(counts)
    assert counts["eval_status"] == "ok"
    _by_words_only(run_report._write_report({**counts, **changed}))


def _comparison(capsys) -> list[str]:
    """What ``--compare`` adds below the figures."""
    code, lines = _run(capsys, "--compare")
    assert code == 0
    return lines[len(lines) - lines[::-1].index("-" * 60) :]


NOTHING = ["no clean nightly report of these questions to compare with"]


def test_compare_lists_the_cases_that_moved_by_number(golden, capsys, monkeypatch):
    assert _comparison(capsys) == NOTHING
    was = {"globex pump": 1, "globex pump #2": 1, "globex pump #3": 4, "globex pump #4": None}
    passed = dict.fromkeys(was, True)
    night = {"eval_case_ranks": was, "eval_case_passed": passed}
    _nightly(monkeypatch, **night, eval_hit_at_5=1.0, eval_mrr=0.75)
    stalled = {"active": 1, "fallback": 3, "off": 0}
    _nightly(monkeypatch, eval_rerank_tally=stalled)  # newer, but measured without the reranker
    _nightly(monkeypatch, eval_golden_hash="0" * 12)  # newer, but another question set

    report, *rest = _comparison(capsys)
    assert report.startswith("report ") and report.endswith(": 2 case(s) changed")
    assert rest == [
        "  #2: 1 -> 2",
        "  #3: 4 -> MISS, ok -> FAIL (expect_substr)",
        "hit@5: 1.0000 -> 0.7500",
        "MRR: 0.7500 -> 0.5000",
        "verified in the top 5: 4 -> 4",
    ]


def test_compare_lists_a_case_that_fails_at_the_same_rank(golden, capsys, monkeypatch):
    """A replaced item comes back beside an answer that has not moved: no rank tells."""
    old = ingest("acme", "note", "Old note", "globex pump of old", uri="n:old")
    _by_words_only(old)

    def show(status: str) -> None:
        with db.transaction() as conn:
            conn.execute("UPDATE items SET status = %s WHERE id = %s", (status, old))

    golden.write_text(
        f'- q: "globex pump"\n  expect_substr: ["valve0"]\n  forbid_item_id: {old}\n'
        f'- q: "globex pump"\n  forbid_item_id: {old}\n'
        '- q: "globex pump"\n  expect_substr: ["valve0"]\n',
        encoding="utf-8",
    )
    show("archived")
    _nightly(monkeypatch)
    show("active")
    report, *rest = _comparison(capsys)
    assert report.endswith(": 2 case(s) changed")
    assert rest[:3] == [
        "  #1: ok -> FAIL (forbid_item_id)",
        "  #2: ok -> FAIL (forbid_item_id)",
        "hit@5: 1.0000 -> 0.3333",
    ]
    _nightly(monkeypatch)
    show("archived")
    assert _comparison(capsys)[1:3] == ["  #1: FAIL -> ok", "  #2: FAIL -> ok"]


def test_compare_after_a_change_of_the_embedder(golden, capsys, monkeypatch):
    """That opens a new eval epoch, but it is the change that one wants to see measured."""
    _nightly(monkeypatch)
    monkeypatch.setattr(settings, "kb_embed_model", settings.kb_embed_model + "-next")
    report, note, *_figures = _comparison(capsys)
    assert report.endswith(": 0 case(s) changed")
    assert note == "(measured with another embedder: model or hosts)"
    _nightly(monkeypatch)  # the first night with the new one: from now on like with like
    assert not [line for line in _comparison(capsys) if "embedder" in line]
    golden.write_text(GOLDEN + "# another set\n", encoding="utf-8")
    assert _comparison(capsys) == NOTHING


def test_the_reranker_is_warm_before_a_case_is_measured(golden, capsys, monkeypatch):
    """Its first answer after a rest comes too late. Without the warm-up the first case would be
    measured on the fused order."""
    monkeypatch.setattr(settings, "kb_rerank_url", "http://127.0.0.1:9")
    asked: list[int] = []

    def post(url, *, json=None, timeout=None):
        asked.append(len(json["documents"]))
        if len(asked) == 1:
            raise httpx.ReadTimeout("still loading")
        scores = [{"index": i, "relevance_score": 1.0 - i / 10} for i in range(asked[-1])]
        return httpx.Response(200, json={"results": scores}, request=httpx.Request("POST", url))

    monkeypatch.setattr(rerank.httpx, "post", post)
    _code, lines = _run(capsys)
    assert "rerank: active 4 / fallback 0 / off 0" in lines


def test_the_exit_code_answers_the_gate_and_a_slip_in_the_file(golden, capsys):
    assert _run(capsys, "--gate", "0.75")[0] == 0
    code, lines = _run(capsys, "--gate", "0.76")
    assert (code, lines[-1]) == (1, "FAIL: hit@5 0.7500 < gate 0.7600")
    golden.write_text(GOLDEN + '- q: "globex pump"\n  expect_substr: [8443]\n', encoding="utf-8")
    code, lines = _run(capsys)
    assert code == 1 and len(lines) == 1, "before any search"
    assert lines[0].startswith("FAIL: golden case #5: expect_substr must be a list of texts")
    golden.unlink()
    assert _run(capsys) == (0, ["golden set is empty or missing; nothing to evaluate"])
