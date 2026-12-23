"""kbrest.review — the review queue over REST, for the owner only.

Owner-only (v1) like the MCP tools: a row's detail can carry titles and ids of other projects.
"""

from __future__ import annotations

from fastapi import APIRouter

from kbcore import review, review_list, scope
from kbrest.schemas import ReviewResolveRequest

router = APIRouter()


@router.get("/api/review")
def api_review(
    show: str = review_list.WAITING,
    project: str | None = None,
    before: int | None = None,
    limit: int = review_list.PAGE,
) -> review_list.ReviewPage:
    scope.require_owner("the review queue")
    return review_list.page(show, project, before, limit)


@router.post("/api/review/{queue_id}/resolve")
def api_review_resolve(queue_id: int, payload: ReviewResolveRequest) -> dict:
    scope.require_owner("the review queue")
    action = payload.action
    if action == "promote":
        return {"item_id": review.promote(queue_id), "action": action}
    if action == "reject":
        return {"item_id": review.reject(queue_id), "action": action}
    if action == "supersede":
        if payload.new_item_id is None:
            raise ValueError("action='supersede' requires new_item_id")
        old = review.resolve_via_supersede(queue_id, payload.new_item_id)
        return {"item_id": old, "new_item_id": payload.new_item_id, "action": action}
    raise ValueError(f"unknown action {action!r}; one of promote|reject|supersede")
