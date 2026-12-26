"""Promote and reject decide about current items only, all or nothing, and leave a trace.

Both used to act whatever had become of the item: a hidden item was reported as promoted, and a
replaced one turned into "archived", which ``kb review restore`` then refused. A promoted web
proposal was live and verified before its supersession failed. And nothing said when, or under
which sign-in, an item had become verified. Real DB (kb_test), Ollama mocked.
"""

from __future__ import annotations

import re
import threading
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from kbcore import (
    consolidation,
    db,
    evidence,
    principals,
    review,
    review_auto,
    review_since,
    scope,
    web_write,
)
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest
from kbcore.items import get_item
from kbcore.review_recency import AUTO_RESOLVE_REASON
from kbcore.supersede import supersede
from kbworker import consolidate, digest

pytestmark = pytest.mark.usefixtures("kb")


def _queued(tag: str, project: str = "acme") -> tuple[int, int]:
    item = ingest(project, "note", f"note {tag}", f"body {tag}", trust="unverified", uri=tag)
    return item, review.queue_review(item, "unverified_extraction", {"rejected_count": 0})


def _row(qid: int) -> tuple[bool, dict]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT resolved, detail FROM review_queue WHERE id = %s", (qid,)
        ).fetchone()


def _retire(item: int, how: str) -> int | None:
    """Retire ``item`` outside the review queue; the item that took over, if one did."""
    if how == "archived":
        with db.transaction() as conn:
            conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (item,))
        return None
    other = ingest("acme", "note", f"instead of {item}", f"the text that stays, not {item}")
    if how == "superseded":
        supersede(item, new_item_id=other, reason=AUTO_RESOLVE_REASON)
    else:
        assert consolidation.mark_duplicate(item, other)
    return other


# --- only current items -------------------------------------------------------------


@pytest.mark.parametrize("decide", [review.promote, review.reject])
@pytest.mark.parametrize(
    ("how", "state"),
    [("superseded", "superseded"), ("duplicate", "a duplicate"), ("archived", "archived")],
)
def test_a_retired_item_is_refused_and_its_successor_named(decide, how, state):
    item, qid = _queued("gone")
    heir = _retire(item, how)
    took_over = f"; item {heir} took over" if heir else ""
    with pytest.raises(InvalidOperation) as refused:
        decide(qid)
    assert str(refused.value) == f"item {item} is {state}{took_over}. Nothing was changed"
    after = get_item(item)
    assert (after.status, after.trust) == (how, "unverified")
    assert _row(qid) == (False, {"rejected_count": 0}), "the row stays open as it was"


@pytest.mark.parametrize("decide", [review.promote, review.reject])
def test_a_decision_waits_for_a_supersession_in_flight(decide):
    """The item is locked, not only looked at: a session may be replacing it right now."""
    item, qid = _queued("race")
    other = ingest("acme", "note", "the new one", "the text that replaces it")
    outcome: dict = {}

    def in_another_session() -> None:
        try:
            outcome["value"] = decide(qid)
        except Exception as e:  # noqa: BLE001 - the assertion below reads the type
            outcome["error"] = e

    with db.transaction() as conn:
        supersede(item, new_item_id=other, reason="corrected", conn=conn)
        thread = threading.Thread(target=in_another_session)
        thread.start()
        thread.join(1.0)
        assert thread.is_alive(), f"it read past the lock: {outcome}"
    thread.join(10.0)
    assert not thread.is_alive() and isinstance(outcome.get("error"), InvalidOperation), outcome
    assert f"item {other} took over" in str(outcome["error"])
    after = get_item(item)
    assert (after.status, after.trust, _row(qid)[0]) == ("superseded", "unverified", False)


def test_a_bulk_run_reports_the_retired_ones_and_goes_on():
    (gone, q_gone), (good, q_good) = _queued("bulk-gone"), _queued("bulk-good")
    heir = _retire(gone, "superseded")
    done = dict(review_auto.bulk_resolve("reject", queue_ids=[q_gone, q_good]))
    assert done[q_gone].startswith(f"error: item {gone} is superseded; item {heir} took over")
    assert done[q_good] == f"rejected item {good} (archived)"
    assert get_item(gone).status == "superseded", "kb review restore can still bring it back"


def test_applying_every_suggestion_goes_on_after_one_that_no_longer_fits():
    """Its loser was folded into a third item: superseding the fold would leave the text that
    search serves as it was, so that row is refused, and the rows after it still count."""
    from kbcli.main import app

    rows = []
    for tag in ("first", "second"):
        (keep, _qk), (lose, _ql) = _queued(f"{tag}-keep"), _queued(f"{tag}-lose")
        qid = review.queue_review(keep, "contradiction", {"a_id": keep, "b_id": lose})
        sugg = {"suggested_resolution": {"keep": keep, "retire": lose, "rule": "test"}}
        assert evidence.update_review_detail(qid, sugg)
        rows.append((qid, lose))
    (folded_row, folded), (good_row, good) = rows
    original = _retire(folded, "duplicate")
    out = CliRunner().invoke(app, ["review", "apply", "--all"])
    assert out.exit_code == 0, out.output
    assert f"[{folded_row}] not applied: item {folded} is a duplicate of item {original}" in (
        out.output
    )
    assert f"[{good_row}] applied: item {good} superseded" in out.output
    assert _row(folded_row)[0] is False and get_item(good).status == "superseded"


def test_a_reviewer_is_not_told_about_a_successor_they_may_not_read():
    item, qid = _queued("wall")
    hidden = ingest("globex", "note", "elsewhere", "the text of globex")
    supersede(item, new_item_id=hidden, reason="moved")
    principals.create_principal("reviewer", kind="token", role="reviewer")
    principals.grant("reviewer", "acme", rw=True)
    with scope.use_principal(principals.resolve_name("reviewer")):
        with pytest.raises(InvalidOperation) as refused:
            review.reject(qid)
    assert str(refused.value) == f"item {item} is superseded. Nothing was changed"


def test_the_review_page_only_dismisses_a_row_whose_item_is_retired(monkeypatch):
    """Its reject button led to "not available with your access", for the owner as well."""
    from kbweb.server import build_app

    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    client = TestClient(build_app(), base_url="https://testserver")
    client.post("/login", data={"token": settings.kb_token})
    item, qid = _queued("web")
    page = client.get("/review?show=all").text
    assert 'value="reject"' in page and f"kb review promote {qid}" in page
    _retire(item, "superseded")
    after = client.get("/review?show=all").text
    assert 'value="reject"' not in after and f"kb review promote {qid}" not in after
    assert 'value="dismiss"' in after and "superseded" in after

    # the page was loaded before the item was replaced
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    late = client.post(f"/resolve/{qid}", data={"csrf": csrf, "action": "reject"})
    assert late.status_code == 403 and "changed since you loaded the page" in late.text
    assert _row(qid)[0] is False


# --- a web proposal is applied whole or not at all -----------------------------------


@pytest.mark.parametrize("how", ["superseded", "duplicate"])
def test_a_proposal_whose_target_is_gone_changes_nothing(how):
    target = ingest("acme", "note", "the port", "The API listens on 8080.")
    proposal, qid = web_write.supersede_for_review(target, new_body="It is 9090.", reason="wrong")
    heir = _retire(target, how)
    before = _row(qid)
    with pytest.raises(InvalidOperation, match=str(heir)):
        review.promote(qid)
    after = get_item(proposal)
    assert (after.status, after.trust) == ("pending", "unverified"), "not live, not verified"
    assert _row(qid) == before and before[0] is False, "the row can be decided again"
    assert get_item(target).superseded_by == (heir if how == "superseded" else None)

    assert review.reject(qid) == proposal  # the way out
    assert get_item(proposal).status == "archived"


def test_the_text_of_a_late_proposal_still_has_a_way_in():
    """Two proposals for one item, and the first is promoted. The second one could only be
    rejected, and its text was refused as duplicate content on every other path."""
    from kbcli.main import app

    target = ingest("acme", "note", "the port", "The API listens on 8080.")
    first, q1 = web_write.supersede_for_review(target, new_body="It is 9090.", reason="wrong")
    second, q2 = web_write.supersede_for_review(target, new_body="9090, local only.", reason="more")
    assert review.promote(q1) == first
    with pytest.raises(InvalidOperation) as refused:
        review.promote(q2)
    assert str(refused.value) == (
        f"item {target} is already superseded; item {first} took over. Nothing was changed. "
        f"To replace another item with this text: kb review promote {q2} --replaces {first}"
    )
    out = CliRunner().invoke(app, ["review", "promote", str(q2), "--replaces", str(first)])
    assert out.exit_code == 0, out.output
    after = get_item(second)
    assert (after.status, after.trust, _row(q2)[0]) == ("active", "verified", True)
    assert get_item(first).superseded_by == second and get_item(target).superseded_by == first


def test_only_a_proposal_can_be_told_what_to_replace():
    item, qid = _queued("plain")
    other = ingest("acme", "note", "another", "another text")
    with pytest.raises(InvalidOperation, match=f"queue row {qid} proposes no replacement"):
        review.promote(qid, replaces=other)
    assert (get_item(item).trust, _row(qid)[0]) == ("unverified", False), "all or nothing"
    assert get_item(other).status == "active"


# --- when, and by which sign-in -------------------------------------------------------


@pytest.mark.parametrize(
    ("principal", "by"),
    [(None, "local"), (scope.OWNER, "token"), (scope.OWNER_SIGNED_IN, "google")],
)
def test_a_promotion_says_when_and_by_which_sign_in(principal, by, caplog):
    caplog.set_level("INFO", logger="kbcore.review")
    item, qid = _queued("stamp")
    before = datetime.now(UTC)
    if principal is None:
        review.promote(qid)
    else:
        with scope.use_principal(principal):
            review.promote(qid)
    resolved, detail = _row(qid)
    assert resolved and detail["promoted"]["by"] == by
    assert before <= datetime.fromisoformat(detail["promoted"]["at"]) <= datetime.now(UTC)
    assert detail["rejected_count"] == 0, "the rest of the detail stays"
    assert f"promoted item {item} (queue {qid}), sign-in: {by}" in caplog.text

    second = review.queue_review(item, "contradiction", {"a_id": item, "b_id": item})
    review.promote(second)  # verified already: nothing became verified now
    assert _row(second) == (True, {"a_id": item, "b_id": item})


def test_new_promotions_are_counted_by_sign_in():
    assert review_since.promotions(None) == {}
    rows = [_queued(f"count{n}")[1] for n in range(4)]
    review.promote(rows[0])
    since = datetime.now(UTC)
    with scope.use_principal(scope.OWNER_SIGNED_IN):
        review.promote(rows[1])
        review.promote(rows[2])
    review.promote(rows[3])
    assert review_since.promotions(since) == {"google": 2, "local": 1}
    assert review_since.promotions(None) == {"google": 2, "local": 2}
    assert review_since.promotions(datetime.now(UTC) + timedelta(hours=1)) == {}


def test_the_morning_push_counts_each_promotion_once():
    consolidate.main()
    rows = [_queued(f"push{n}")[1] for n in range(3)]
    with scope.use_principal(scope.OWNER_SIGNED_IN):
        for qid in rows[:2]:
            review.promote(qid)
    review.promote(rows[2])
    counts = consolidate.main()
    assert counts["newly_verified"] == {"google": 2, "local": 1}
    assert "newly verified: 3 (google 2, local 1)" in digest.digest_lines(counts)
    report = get_item(counts["report_item_id"])
    assert report.meta["newly_verified"] == {"google": 2, "local": 1}

    quiet = consolidate.main()
    assert quiet["newly_verified"] == {}
    assert not any("newly verified" in line for line in digest.digest_lines(quiet))


def test_the_report_counts_verified_notes_replaced_by_unverified_ones_once():
    old = ingest("acme", "note", "Port", "Use 8080.")
    other = ingest("acme", "note", "Protocol", "Use HTTP.")
    new = ingest("acme", "note", "Try another port", "Try 9090.", trust="unverified")
    supersede(old, new_item_id=new, reason="moved")
    supersede(other, new_body="Use HTTPS.", reason="changed")

    counts = consolidate.main()
    report = get_item(counts["report_item_id"])
    assert "- verified_replaced_by_unverified: 1" in report.body
    assert report.meta["unverified_replacements"] == [[old, new]]
    assert f"verified replaced by unverified: 1 ({old} -> {new})" in digest.digest_lines(counts)

    many = digest.digest_lines({"unverified_replacements": [[n, n + 100] for n in range(1, 8)]})
    assert many == [
        "verified replaced by unverified: 7 "
        "(1 -> 101, 2 -> 102, 3 -> 103, 4 -> 104, 5 -> 105, +2 more)"
    ]

    quiet = consolidate.main()
    assert quiet["verified_replaced_by_unverified"] == 0
    assert not any("verified replaced by unverified" in line for line in digest.digest_lines(quiet))


def test_the_cap_cannot_cut_the_newly_verified_line():
    """A whole project promoted by one call is what the line is for."""
    counts = {
        "queued_drained": 1,
        "queued_items_saved": 1,
        "review_triaged": 1,
        "auto_applied": 1,
        "stopped": {"summaries_written": {"reason": "deadline", "deferred": 4}},
        "newly_verified": {"google": 412},
        "contradiction_pairs_judged": 9,
    }
    assert digest.digest_lines(counts)[5:] == [
        "newly verified: 412 (google 412)",
        "judged pairs: 9",
    ]
