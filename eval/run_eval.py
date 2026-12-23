"""eval/run_eval.py — the search test by hand: hit@5, MRR and the rank of every case (DATA-5).

The same replay as the nightly sentinel's (``kbcore.eval_harness``, ``kbworker.eval_sentinel``), so
the figures can be held against a nightly report. The questions are private: a case is shown by its
NUMBER in the file, and only ``--text`` prints the questions and what a failed case looked for.

  make eval                          every case, then the figures
  make eval EVAL_FLAGS=--compare     also the cases that changed since the newest clean nightly
                                     report of the same questions

Exits non-zero when the file holds a slip, or when --gate is given and hit@5 falls below it.
"""

from __future__ import annotations

import argparse
import sys

from kbcore import eval_baseline, eval_epoch, eval_golden, eval_harness, rerank
from kbcore.items import get_item
from kbcore.models import ItemDetail
from kbworker import eval_cases, eval_sentinel


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--gate", type=float, default=None, help="fail (exit 1) if hit@5 < GATE")
    parser.add_argument("--text", action="store_true", help="print the private questions too")
    parser.add_argument(
        "--compare",
        action="store_true",
        help="list the cases whose rank or verdict differs from the newest clean nightly report",
    )
    args = parser.parse_args(argv)

    try:
        golden = eval_harness.load_golden()
    except eval_golden.GoldenSlip as slip:  # it names the case by number
        print(f"FAIL: {slip}")
        return 1
    if not golden:
        print("golden set is empty or missing; nothing to evaluate")
        return 0
    eval_sentinel._warm_and_arm({})  # the reranker's first answers are slow and would fall back
    results, hit_at_5, mrr = eval_harness.evaluate(golden=golden)
    tally = rerank.outcome_tally(len(golden))
    top5 = eval_sentinel._trust_composition(golden)  # a second replay, as in the nightly run

    print("case  rank  status")
    for number, r in enumerate(results, 1):
        print(_case_line(number, r, args.text))
    print("-" * 60)
    print(f"eval epoch {eval_epoch.golden_hash()}   queries: {len(results)}")
    print(f"hit@5: {hit_at_5:.4f}   MRR: {mrr:.4f}")
    print(f"rerank: active {tally['active']} / fallback {tally['fallback']} / off {tally['off']}")
    print(f"top 5: {top5['eval_top5_verified']} of {top5['eval_top5_results']} hits are verified")
    if args.compare:
        _compare(results, hit_at_5, mrr, top5["eval_top5_verified"])
    if args.gate is not None and hit_at_5 < args.gate:
        print(f"FAIL: hit@5 {hit_at_5:.4f} < gate {args.gate:.4f}")
        return 1
    return 0


def _case_line(number: int, r: eval_harness.CaseResult, text: bool) -> str:
    rank = r.rank if r.rank is not None else "-" if r.passed else "MISS"
    line = f"{number:>4}  {rank!s:<4}  {_verdict(r, text)}"
    return f"{line}  {r.query}" if text else line


def _verdict(r: eval_harness.CaseResult, text: bool = False) -> str:
    failed = [f"{c.name}: {c.detail}" if text else c.name for c in r.criteria if not c.ok]
    return f"FAIL ({'; '.join(failed)})" if failed else "ok"


def _last_report() -> ItemDetail | None:
    """The newest clean nightly report that asked the questions of this same file.

    One of the same eval epoch comes first. After a change of the embedder there is none yet,
    and just then the comparison is wanted: so the newest one counts if only the embedder differs.
    """
    if prior := eval_baseline.previous_eval_metrics(eval_epoch.golden_hash()):
        return get_item(prior["report_id"])
    if prior := eval_baseline.previous_eval_metrics():
        report = get_item(prior["report_id"])
        if report.meta.get("eval_golden_hash") == eval_epoch.golden_hash(inputs=report.meta):
            return report
    return None


def _compare(results: list, hit_at_5: float, mrr: float, verified: int) -> None:
    """The cases whose rank or verdict changed since that report, by number."""
    print("-" * 60)
    report = _last_report()
    then = report.meta.get("eval_case_ranks") if report else None
    if not isinstance(then, dict):
        print("no clean nightly report of these questions to compare with")
        return
    passed = report.meta.get("eval_case_passed") or {}
    keys = eval_cases.per_case_keys(results)["eval_case_ranks"]  # the report's keys, in file order
    changed = []
    for number, (key, r) in enumerate(zip(keys, results, strict=True), 1):
        what = []
        if then.get(key) != r.rank:
            what.append(f"{then.get(key) or 'MISS'} -> {r.rank or 'MISS'}")
        if passed.get(key, r.passed) != r.passed:  # also at the same rank: a forbidden item is back
            what.append("FAIL -> ok" if r.passed else f"ok -> {_verdict(r)}")
        if what:
            changed.append(f"  #{number}: {', '.join(what)}")
    night = f"{report.created_at:%Y-%m-%d}"
    print(f"report {report.item_id} of {night}: {len(changed)} case(s) changed")
    if report.meta.get("eval_golden_hash") != eval_epoch.golden_hash():
        print("(measured with another embedder: model or hosts)")
    for line in changed:
        print(line)
    print(f"hit@5: {report.meta['eval_hit_at_5']:.4f} -> {hit_at_5:.4f}")
    print(f"MRR: {report.meta['eval_mrr']:.4f} -> {mrr:.4f}")
    print(f"verified in the top 5: {report.meta.get('eval_top5_verified', '?')} -> {verified}")


if __name__ == "__main__":
    sys.exit(main())
