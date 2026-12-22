"""Facts of which every copy was archived as a duplicate of the other, and the way back."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import consolidation, db, lost_copies, principals, review, review_triage, scope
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
    assert "no fact lost all its copies" in runner.invoke(app, ["repair", "lost-copies"]).output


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
    assert {c_.skip for c_ in found} == {lost_copies.NOISE, lost_copies.NEWER}
    assert not any(c_.restored for c_ in lost_copies.restore(found))
    assert _state(a, b, c, d, e, f) == [
        "archived",
        "active",
        "archived",
        "archived",
        "archived",
        "superseded",
    ]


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
