"""Facts of which every copy was archived as a duplicate of the other, and the way back."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import (
    consolidation,
    db,
    graph,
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
    (_g, qg), (h, _qh) = _pair("fold")
    assert consolidation.mark_duplicate(h, canon)
    review.reject(qg)  # its other copy is not active, but what that one was folded into is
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


def _age_verdicts() -> None:
    """Past the nightly's waiting time."""
    with db.transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET detail = jsonb_set(detail, '{triage,at}', to_jsonb(%s::text)) "
            "WHERE detail ? 'triage'",
            ((datetime.now(UTC) - timedelta(days=10)).isoformat(),),
        )


def test_a_living_copy_whose_verdict_was_sent_back_still_counts(kb):
    """C said "duplicate of A". With A archived its target is dead, so the nightly sends the
    verdict back, and a new one no longer names A. Without the old one A came back beside C."""
    (a, qa), (b, qb) = _pair("living")
    c, qc = _note("living-c")
    _verdict(qc, "reject_duplicate", a)
    review.reject(qa)
    review.reject(qb)
    assert lost_copies.find() == []
    _age_verdicts()
    assert review_apply.auto_apply_rejects()["triage_invalidated"] == 1
    assert lost_copies.find() == []
    _verdict(qc, "keep")
    assert lost_copies.find() == []
    assert _state(a, b, c) == ["archived", "archived", "active"]


def _reject_as_before(qid: int) -> None:
    """What `review.reject` did to an item that was already replaced or folded: it refuses such
    an item since 2026-12-23, and the rows it closed before that are still there."""
    with pytest.raises(InvalidOperation, match="took over"):
        review.reject(qid)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE items SET status = 'archived', updated_at = now() "
            "WHERE id = (SELECT item_id FROM review_queue WHERE id = %s)",
            (qid,),
        )
        conn.execute("UPDATE review_queue SET resolved = true WHERE id = %s", (qid,))


def test_rejecting_a_replaced_or_folded_item_does_not_make_it_lost(kb):
    """`review.reject` set "archived" whatever the item was. A replaced one would come back
    beside its corrected version, a folded one beside its original."""
    (a, qa), (_b, qb) = _pair("replaced")
    supersede(a, new_body="the corrected version", reason="it was wrong")
    _reject_as_before(qa)
    review.reject(qb)
    assert {c.skip for c in lost_copies.find()} == {lost_copies.NEWER}

    (d, qd), (_e, qe) = _pair("folded")
    original, _q = _note("folded-original")
    assert consolidation.mark_duplicate(d, original)
    _reject_as_before(qd)
    review.reject(qe)
    found = [c for c in lost_copies.find() if c.item_id in (d, _e)]
    assert [(c.item_id, c.skip) for c in found] == [(d, lost_copies.LINKED)], "shown, but it stays"


def test_a_note_that_was_confirmed_before_it_was_archived_stays_away(kb):
    """The bulk path never took confirmed items, so this one went for another reason."""
    (a, qa), (b, qb) = _pair("confirmed")
    review.promote(qa)
    review.reject(qb)
    with db.transaction() as conn:  # the archive of old items leaves no mark in meta
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (a,))
    assert {c.skip for c in lost_copies.find()} == {lost_copies.OTHER_REASON}


def test_the_list_can_be_narrowed_to_one_day_and_single_items_left_out(kb):
    pairs = [_pair(f"narrow{n}") for n in range(3)]
    for (_a, qa), (_b, qb) in pairs:
        review.reject(qa)
        review.reject(qb)
    (first, second, third) = (a for (a, _), _ in pairs)
    with db.transaction() as conn:
        conn.execute("UPDATE items SET updated_at = '2026-08-22 12:00+00' WHERE id = %s", (first,))
        conn.execute("UPDATE items SET updated_at = '2026-08-22 12:00+00' WHERE id = %s", (second,))
    argv = ["repair", "lost-copies", "--left-on", "2026-08-22", "--exclude", f"{second}"]
    out = runner.invoke(app, [*argv, "--apply"], input="y\n")
    assert out.exit_code == 0 and "archived 2026-08-22" in out.output, out.output
    assert _state(first, second, third) == ["active", "archived", "archived"]
    assert runner.invoke(app, ["repair", "lost-copies", "--left-on", "August"]).exit_code == 1


def _lost_pairs(count: int) -> list[tuple[int, int]]:
    """Facts of which both copies are gone, the older one first."""
    pairs = [_pair(f"gone{n}") for n in range(count)]
    for (_a, qa), (_b, qb) in pairs:
        review.reject(qa)
        review.reject(qb)
    return [(a, b) for (a, _), (b, _) in pairs]


def test_a_number_to_leave_out_that_fits_nothing_stops_the_repair(kb):
    """A typing error in the list brought back just the note that was meant to stay away."""
    (a, _b), (c, _d) = _lost_pairs(2)
    for more in ([], ["--apply"], ["--apply", "--left-on", "2026-01-01"]):
        argv = ["repair", "lost-copies", "--exclude", f"{c},990,991", *more]
        out = runner.invoke(app, argv, input="y\n")
        assert out.exit_code == 1 and "#990, #991" in out.output, out.output
        assert (f"#{c}" in out.output) == ("--left-on" in more), "nothing was archived that day"
    assert _state(a, c) == ["archived", "archived"]


def test_a_fact_is_left_out_by_any_of_its_copies_and_by_every_exclude(kb):
    (a, _b), (c, d), (e, f), (g, h) = _lost_pairs(4)
    argv = ["repair", "lost-copies", "--exclude", f"{d}", "--exclude", f"{e}, {h}", "--apply"]
    out = runner.invoke(app, argv, input="y\n")
    assert out.exit_code == 0 and "1 fact(s)" in out.output, out.output
    assert _state(a, c, d, e, f, g, h) == ["active", *["archived"] * 6]


def test_a_fact_that_only_a_link_keeps_off_the_list_is_shown_and_stays(kb):
    """`kb link` writes the same edge as a duplicate mark. The fact counted as still there, and
    nobody was told; two lost facts with a link between them came back as one."""
    (a, qa), (b, qb) = _pair("tied")
    living, _q = _note("a decision about something else")
    graph.link(b, "derived_from", living)
    (c, qc), (d, qd) = _pair("one")
    (e, qe), (f, qf) = _pair("two")
    graph.link(d, "derived_from", e)
    for qid in (qa, qb, qc, qd, qe, qf):
        review.reject(qid)

    linked = lost_copies.LINKED
    assert [(x.item_id, x.skip) for x in lost_copies.find()] == [
        (c, None),
        (a, linked),
        (e, linked),
    ]
    out = runner.invoke(app, ["repair", "lost-copies", "--apply"], input="y\n")
    assert out.exit_code == 0 and out.output.count(linked) == 2, out.output
    assert _state(a, b, c, d, e, f) == ["archived", "archived", "active", *["archived"] * 3]
    assert [(x.item_id, x.skip) for x in lost_copies.find()] == [(a, linked), (e, linked)]


def test_a_link_hides_no_lost_fact_whatever_is_at_its_other_end(kb):
    """The other end lives in another project, was noise or was replaced: that says nothing about
    this fact. And a copy that the nightly folded can have a link from before or after that."""
    pairs = [_pair(f"end{n}") for n in range(5)]
    far, _q = _note("a decision of another project", "other")
    noise, q_noise = _note("noise")
    _verdict(q_noise, "reject_noise")
    was, _q = _note("was")
    living, _q = _note("a decision about something else")
    (g, _qg), (h, _qh) = pairs[4]
    assert consolidation.mark_duplicate(h, g)
    for (_a, (b, _qb)), end in zip(pairs, (far, noise, was, living, living), strict=True):
        graph.link(b, "derived_from", end)
    supersede(was, new_body="the newer version", reason="corrected")
    (e, _qe), (f, _qf) = pairs[3]
    assert consolidation.mark_duplicate(f, e)
    for qid in (q_noise, *(qa for (_a, qa), _b in pairs), *(qb for _a, (_b, qb) in pairs[:3])):
        review.reject(qid)

    linked = [(a, lost_copies.LINKED) for (a, _qa), _b in pairs]
    assert [(c.item_id, c.skip) for c in lost_copies.find()] == linked
    out = runner.invoke(app, ["repair", "lost-copies", "--apply"]).output
    assert "5 left out" in out and "nothing to bring back" in out, out


def test_two_facts_with_a_link_between_them_keep_their_own_copies_and_reasons(kb):
    """--exclude with a copy of the second fact left out the first one as well."""
    (a, b), (c, d) = _lost_pairs(2)
    graph.link(b, "derived_from", c)
    argv = ["repair", "lost-copies", "--exclude", f"{d}", "--apply"]
    out = runner.invoke(app, argv, input="y\n")
    assert out.exit_code == 0 and "1 fact(s)" in out.output, out.output
    assert _state(a, b, c, d) == ["active", *["archived"] * 3]

    (e, qe), (_f, qf) = _pair("noise")
    _verdict(qf, "reject_noise")
    graph.link(d, "derived_from", e)
    review.reject(qe)
    review.reject(qf)
    assert [(x.item_id, x.skip, x.members) for x in lost_copies.find()] == [
        (e, lost_copies.OTHER_REASON, (e,)),
        (c, lost_copies.LINKED, (c, d)),
    ]


def test_a_stamp_from_before_the_damage_does_not_hide_it(kb):
    """Both rows carry the mark of an earlier undo, which `review.reject` leaves in place."""
    (a, qa), (b, qb) = _pair("stamped")
    _age_verdicts()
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
