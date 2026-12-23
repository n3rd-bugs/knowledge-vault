"""kbworker.eval_group — the search test asked the way a session hook asks (report only).

The nightly test searches as the owner: every project, five hits. Most searches come from the
hook that runs at each prompt instead. It reads three hits, its token sees one project and the
other projects of the same group (``KB_PROJECT_GROUPS``), and its own project is favoured. This
module asks the questions once more like that, from the project that holds the answer, so the
figures show whether the sibling projects push an answer out of the three places.

``KB_EVAL_GROUP_VARIANT`` switches it on; it costs one more search per question. A question is
skipped when nothing answered it tonight or when its answer's project is in no group. Only
numbers reach the report, and no floor and no alarm hangs on them. The principal exists in this
process only (no credential), and ``evaluate`` searches with ``tool=None``: nothing is logged as
use of an item.
"""

from __future__ import annotations

from typing import Any

from kbcore import eval_criteria, eval_harness, project_groups, scope
from kbcore.errors import NotFound
from kbcore.items import get_item
from kbworker import eval_cases


def _home(case: dict, result: Any) -> str | None:
    """The project that holds the answer: of the pinned item, else of tonight's first match."""
    if "expect_item_id" in case:
        answer = eval_criteria._chain_head(case["expect_item_id"])
    elif "expect_item_id_raw" in case:
        answer = case["expect_item_id_raw"]
    elif result.rank:
        answer = result.top_ids[result.rank - 1]
    else:
        return None
    try:
        return get_item(answer, with_relations=False).project
    except NotFound:
        return None


def group_variant(golden: list[dict], results: list[Any]) -> dict[str, Any]:
    """The report's ``eval_group_*`` figures; ``results`` is the primary replay of ``golden``."""
    asked = []
    for case, result in zip(golden, results, strict=True):
        home = _home(case, result)
        siblings = project_groups.siblings(home) if home else None
        if not siblings:
            continue
        reader = scope.Principal(
            name="search test", read_projects=siblings | {home}, caps=frozenset({scope.CAP_SEARCH})
        )
        from_home = {**case, "kwargs": {**(case.get("kwargs") or {}), "boost_project": home}}
        with scope.use_principal(reader):
            asked += eval_harness.evaluate(golden=[from_home], k=eval_cases.HOOK_K)[0]
    figures: dict[str, Any] = {"eval_group_skipped": len(golden) - len(asked)}
    if scores := eval_cases.window_scores(asked, eval_cases.HOOK_K):
        figures["eval_group_hit_at_3"] = round(scores[0], 4)
        figures["eval_group_mrr"] = round(scores[1], 4)
    return figures
