"""Facts of which every copy was archived as a duplicate of the other, and the way back."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import (
    consolidation,
    db,
    items,
    lost_copies,
    principals,
    resend_repair_items,
    review,
    review_apply,
    review_triage,
    scope,
)
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest
from kbcore.review import queue_review
from kbcore.supersede import supersede

runner = CliRunner()


def _note(tag: str, project: str = "p") -> tuple[int, int]:
    item = ingest(project, "note", f"note {tag}", f"body {tag}", trust="unverified", uri=tag)
    return item, queue_review(item, "unverified_extraction", {"rejected_count": 0})


def _verdict(qid: int, action: str, dup_of: int | None = None) -> None:
    assert review_triage.store_triage(qid, {"action": action, "dup_of": dup_of, "rationale": "t"})


def _state(*items: int) -> list[str]:
    with db.connect() as conn:
        rows = dict(
            conn.execute(
                "SELECT id, status FROM items WHERE id = ANY(%s)", (list(items),)
            ).fetchall()
        )
    return [rows[i] for i in items]


def _pair(tag: str, project_b: str = "p") -> tuple[tuple[int, int], tuple[int, int]]:
    a, b = _note(f"{tag}-a"), _note(f"{tag}-b", project_b)
    _verdict(a[1], "reject_duplicate", b[0])
    _verdict(b[1], "reject_duplicate", a[0])
    return a, b


def test_one_copy_comes_back_and_only_with_apply(kb):
    (a, qa), (b, qb) = _pair("both")
    review.reject(qa)
    review.reject(qb)  # what the old bulk path did with a pair
    assert _state(a, b) == ["archived", "archived"]

    dry = runner.invoke(app, ["repair", "lost-copies"])
    assert dry.exit_code == 0 and "would come back" in dry.output and "1 fact(s)" in dry.output
    assert _state(a, b) == ["archived", "archived"]
    done = runner.invoke(app, ["repair", "lost-copies", "--apply"], input="y\n")
    assert done.exit_code == 0 and "BACK" in done.output, done.output
    assert _state(a, b) == ["active", "archived"], "one copy, the older one"
    with db.connect() as conn:
        resolved, detail = conn.execute(
            "SELECT resolved, detail FROM review_queue WHERE id = %s", (qa,)
        ).fetchone()
    assert resolved and detail["restored"]["reason"] == "no copy was left"
    assert "no fact lost a copy this way" in runner.invoke(app, ["repair", "lost-copies"]).output


def test_a_pair_across_projects_gets_a_copy_in_each(kb):
    (a, qa), (b, qb) = _pair("wall", project_b="other")
    review.reject(qa)
    review.reject(qb)
    assert {(c.item_id, c.project) for c in lost_copies.find()} == {(a, "p"), (b, "other")}
    assert [c.item_id for c in lost_copies.find("other")] == [b]


def test_what_is_not_lost_is_not_touched(kb):
    (a, qa), (b, _qb) = _pair("alive")
    review.reject(qa)  # b is still there
    canon, _q = _note("canon")
    dup, q_dup = _note("dup")
    _verdict(q_dup, "reject_duplicate", canon)
    assert consolidation.mark_duplicate(dup, canon)  # the nightly's own fold
    assert lost_copies.find() == []

    (c, qc), (d, qd) = _pair("noise")
    review.reject(qc)
    _verdict(qd, "reject_noise")
    review.reject(qd)
    (e, qe), (f, _qf) = _pair("newer")
    review.reject(qe)
    supersede(f, new_body="the newer version", reason="corrected")
    found = lost_copies.find()
    assert {c_.skip for c_ in found} == {lost_copies.OTHER_REASON, lost_copies.NEWER}
    assert not any(c_.restored for c_ in lost_copies.restore(found))
    assert _state(a, b, c, d, e, f) == [
        "archived",
        "active",
        "archived",
        "archived",
        "archived",
        "superseded",
    ]


def test_a_note_that_was_rejected_on_purpose_never_comes_back(kb):
    """The older copy was wrong and the owner rejected it, or archived it with a reason. The
    copy that the bulk path took is no reason to bring either of them back."""
    wrong, q_wrong = _note("wrong")
    copy, q_copy = _note("copy-of-wrong")
    _verdict(q_wrong, "keep")
    _verdict(q_copy, "reject_duplicate", wrong)
    review.reject(q_wrong)
    review.reject(q_copy)
    (e, _qe), (f, qf) = _pair("reason")
    assert items.archive_item(e, reason="wrong: fabricated")
    review.reject(qf)
    found = lost_copies.find()
    assert {(c.item_id, c.skip) for c in found} == {
        (copy, lost_copies.OTHER_REASON),
        (f, lost_copies.OTHER_REASON),
    }
    lost_copies.restore(found)
    assert set(_state(wrong, copy, e, f)) == {"archived"}


def test_copies_that_a_repair_archived_are_not_lost(kb):
    """`kb repair resend-dups` archives re-sent copies on purpose and closes their rows bare."""
    (a, _qa), (b, _qb) = _pair("resent")
    done = resend_repair_items.archive_items(
        [a, b], reason="re-sent", archived={"by": "test"}, repair={"id": "r1"}
    )
    assert _state(a, b) == ["archived", "archived"], done
    assert lost_copies.find() == []


def test_a_stamp_from_before_the_damage_does_not_hide_it(kb):
    """Both rows carry the mark of an earlier undo, which `review.reject` leaves in place."""
    (a, qa), (b, qb) = _pair("stamped")
    with db.transaction() as conn:  # past the nightly's waiting time
        conn.execute(
            "UPDATE review_queue SET detail = jsonb_set(detail, '{triage,at}', to_jsonb(%s::text))",
            ((datetime.now(UTC) - timedelta(days=10)).isoformat(),),
        )
    assert review_apply.auto_apply_rejects()["applied_duplicate"] == 1
    assert review_apply.undo_auto_applied(datetime.now(UTC) - timedelta(hours=1))
    review.reject(qa)
    review.reject(qb)
    assert [(c.item_id, c.skip) for c in lost_copies.find()] == [(a, None)]


def test_a_copy_in_another_project_is_counted_and_left_alone(kb):
    """The owner's searches still find the fact; a machine token of the project does not."""
    (a, qa), (b, _qb) = _pair("wall2", project_b="other")
    review.reject(qa)
    (only,) = lost_copies.find()
    assert (only.item_id, only.project, only.skip) == (a, "p", lost_copies.ELSEWHERE)
    out = runner.invoke(app, ["repair", "lost-copies", "--apply"]).output
    assert "1 more left one project only" in out and "nothing to bring back" in out
    assert _state(a, b) == ["archived", "active"]


def test_only_the_owner_and_only_what_is_still_retired(kb):
    (a, qa), (b, qb) = _pair("race")
    review.reject(qa)
    review.reject(qb)
    (found,) = lost_copies.find()
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'superseded' WHERE id = %s", (a,))
    assert not lost_copies.restore([found])[0].restored
    assert _state(a, b) == ["superseded", "archived"]
    principals.create_principal("grantee")
    with scope.use_principal(principals.resolve_name("grantee")):
        for call in (lost_copies.find, lambda: lost_copies.restore([found])):
            with pytest.raises(InvalidOperation):
                call()
