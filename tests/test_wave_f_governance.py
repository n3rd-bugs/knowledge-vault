"""Wave F governance package (review #5): wall-blocked disposition (val-3),
the `kb review bulk --suggested-rejects` owner path (strat-8), and the
untriaged-pool gauge beside the eligible-flow activity counters (val-5).

Real DB (kb_test via the ``kb`` fixture); the LLM is never called — triage
suggestions are written production-shaped via review_triage.store_triage and
backdated (the test_auto_apply pattern). Everything asserted is an Invariant-5
status flip: nothing is deleted, no trust changes, and the project wall itself
(1a854ce) is untouched — only ROWS the wall already ruled on are disposed.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from kbcore import (
    db,
    review,
    review_apply,
    review_apply_rails,
    review_auto,
    review_bulk_rejects,
    review_rejects,
    review_triage,
)
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest
from kbcore.items import log_access
from kbcore.review import queue_review

runner = CliRunner()


# --- helpers (test_auto_apply shapes) ----------------------------------------


def _unverified(tag: str, project: str = "p") -> tuple[int, int]:
    """One unverified item + its open unverified_extraction row."""
    item_id = ingest(project, "note", f"note {tag}", f"body {tag}", trust="unverified", uri=tag)
    return item_id, queue_review(item_id, "unverified_extraction", {"rejected_count": 0})


def _triage(qid: int, action: str, dup_of: int | None = None, days_old: float = 10) -> None:
    """Store a production-shaped triage suggestion, backdated past the cooling rail."""
    assert review_triage.store_triage(qid, {"action": action, "dup_of": dup_of, "rationale": "t"})
    at = (datetime.now(UTC) - timedelta(days=days_old)).isoformat()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET detail = jsonb_set(detail, '{triage,at}', to_jsonb(%s::text)) "
            "WHERE id = %s",
            (at, qid),
        )


def _row(qid: int) -> tuple[bool, dict]:
    with db.connect() as conn:
        r = conn.execute(
            "SELECT resolved, detail FROM review_queue WHERE id = %s", (qid,)
        ).fetchone()
    return bool(r[0]), (r[1] if isinstance(r[1], dict) else {})


def _status(item_id: int) -> str:
    with db.connect() as conn:
        return conn.execute("SELECT status FROM items WHERE id = %s", (item_id,)).fetchone()[0]


@pytest.fixture(autouse=True)
def _auto_apply_defaults(monkeypatch):
    """Pin the knobs so a live .env cannot decide what these tests measure."""
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    monkeypatch.setattr(settings, "kb_auto_apply_cooling_days", 3)


# --- wall_blocked disposition (val-3) ----------------------------------------


def test_close_wall_blocked_resolves_only_the_walled_aged_stock(kb):
    # Wall-blocked: cross-project retirement, aged past cooling, never accessed.
    canon_other = ingest("other", "note", "canon-x", "surviving body x", uri="wb-canon")
    blocked, q_blocked = _unverified("wb-dup", project="p")
    _triage(q_blocked, "reject_duplicate", dup_of=canon_other)
    # Same-project duplicate: appliable, therefore NOT wall-blocked.
    same_canon = ingest("p", "note", "canon-same", "surviving body same", uri="wb-same-canon")
    same, q_same = _unverified("wb-same", project="p")
    _triage(q_same, "reject_duplicate", dup_of=same_canon)
    # Cross-project but still cooling: the owner has not seen 3 digests yet.
    fresh_canon = ingest("other", "note", "canon-fresh", "surviving fresh", uri="wb-fresh-canon")
    fresh, q_fresh = _unverified("wb-fresh", project="p")
    _triage(q_fresh, "reject_duplicate", dup_of=fresh_canon, days_old=1)
    # Cross-project but recently recalled: rail 2 hands it to the human.
    used_canon = ingest("other", "note", "canon-used", "surviving used", uri="wb-used-canon")
    used, q_used = _unverified("wb-used", project="p")
    _triage(q_used, "reject_duplicate", dup_of=used_canon)
    log_access(used, "kb_get")

    assert review_rejects.close_wall_blocked_rows() == 1
    resolved, detail = _row(q_blocked)
    assert resolved is True
    assert detail["auto_resolution"]["kind"] == "wall_blocked"
    assert detail["triage"]["action"] == "reject_duplicate", "the verdict is preserved"
    assert _status(blocked) == "active", "the ITEM is untouched — the wall's ruling stands"
    for q, item in ((q_same, same), (q_fresh, fresh), (q_used, used)):
        assert _row(q)[0] is False and _status(item) == "active"
    assert review_rejects.close_wall_blocked_rows() == 0, "idempotent: the stock is disposed"


def test_wall_blocked_close_is_reversible_and_the_reopen_sticks(kb):
    canon = ingest("other", "note", "u-canon", "surviving u", uri="u-canon")
    dup, qid = _unverified("u-dup", project="p")
    _triage(qid, "reject_duplicate", dup_of=canon)
    assert review_rejects.close_wall_blocked_rows() == 1

    since = datetime.now(UTC) - timedelta(minutes=5)
    assert review_rejects.undo_wall_blocked(since, dry_run=True) == [qid]
    assert _row(qid)[0] is True, "dry run writes nothing"
    assert review_rejects.undo_wall_blocked(since) == [qid]
    resolved, detail = _row(qid)
    assert resolved is False
    assert detail["auto_resolution"]["kind"] == "wall_blocked"
    assert detail["auto_resolution"]["undone_at"], "the reopen is stamped"
    assert _status(dup) == "active"
    # The stamp is a PERMANENT veto (candidates() excludes undone rows), so the
    # next nightly close cannot silently re-close what the owner reopened.
    assert review_rejects.close_wall_blocked_rows() == 0
    assert _row(qid)[0] is False
    assert review_rejects.undo_wall_blocked(since) == [], "an open row is not re-undone"


def test_close_wall_blocked_respects_the_kill_switch(kb, monkeypatch):
    canon = ingest("other", "note", "k-canon", "surviving k", uri="k-canon")
    _dup, qid = _unverified("k-dup", project="p")
    _triage(qid, "reject_duplicate", dup_of=canon)
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", False)
    assert review_rejects.close_wall_blocked_rows() == 0
    assert _row(qid)[0] is False


def test_undo_wall_blocked_requires_an_aware_datetime(kb):
    with pytest.raises(InvalidOperation):
        review_rejects.undo_wall_blocked(datetime(2026, 1, 1))  # noqa: DTZ001 — the point


# --- the owner bulk-reject path (strat-8) ------------------------------------


def test_list_suggested_rejects_selection(kb):
    noise, q_noise = _unverified("s-noise", project="p")
    _triage(q_noise, "reject_noise")
    canon = ingest("p", "note", "s-canon", "surviving s", uri="s-canon")
    _dup, q_dup = _unverified("s-dup", project="p")
    _triage(q_dup, "reject_duplicate", dup_of=canon)
    _keep, q_keep = _unverified("s-keep", project="p")
    _triage(q_keep, "keep")
    _plain, _q_plain = _unverified("s-plain", project="p")  # no verdict at all
    _other, q_other = _unverified("s-other", project="q")
    _triage(q_other, "reject_noise")
    retired, q_retired = _unverified("s-retired", project="p")
    _triage(q_retired, "reject_noise")
    with db.transaction() as conn:  # retired out-of-band: the moot sweep's job
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (retired,))

    rows = review_rejects.list_suggested_rejects()
    assert {r["queue_id"] for r in rows} == {q_noise, q_dup, q_other}
    assert rows[0]["queue_id"] == q_noise, "oldest first"
    assert rows[0]["item_id"] == noise and rows[0]["project"] == "p"
    assert {r["action"] for r in rows} == {"reject_noise", "reject_duplicate"}
    only_p = review_rejects.list_suggested_rejects(project="p")
    assert {r["queue_id"] for r in only_p} == {q_noise, q_dup}
    assert [r["queue_id"] for r in review_rejects.list_suggested_rejects(limit=1)] == [q_noise]


def test_cli_suggested_rejects_dry_run_is_the_default(kb):
    from kbcli.main import app

    item, qid = _unverified("cli-sr", project="p")
    _triage(qid, "reject_noise")
    res = runner.invoke(app, ["review", "bulk", "--suggested-rejects"])
    assert res.exit_code == 0
    assert "dry run: 1 item(s) would be archived" in res.output
    assert _row(qid)[0] is False and _status(item) == "active"
    # The explicit spelling the weekly report advertises behaves identically,
    # and --dry-run wins over --apply when both are passed.
    for argv in (
        ["review", "bulk", "--suggested-rejects", "--dry-run"],
        ["review", "bulk", "--suggested-rejects", "--apply", "--dry-run"],
    ):
        res = runner.invoke(app, argv)
        assert res.exit_code == 0 and _status(item) == "active"


def test_cli_suggested_rejects_apply_confirms_then_archives(kb):
    from kbcli.main import app

    item, qid = _unverified("cli-sra", project="p")
    _triage(qid, "reject_noise")
    res = runner.invoke(app, ["review", "bulk", "--suggested-rejects", "--apply"], input="n\n")
    assert res.exit_code != 0 and _status(item) == "active", "declining writes nothing"
    res = runner.invoke(app, ["review", "bulk", "--suggested-rejects", "--apply"], input="y\n")
    assert res.exit_code == 0
    assert "1 archived, 0 error(s)" in res.output
    assert _status(item) == "archived" and _row(qid)[0] is True


def _dup_pair(tag: str, project_b: str = "p") -> tuple[tuple[int, int], tuple[int, int]]:
    """Two items whose stored verdicts name each other as the original."""
    a, qa = _unverified(f"{tag}-a", project="p")
    b, qb = _unverified(f"{tag}-b", project=project_b)
    _triage(qa, "reject_duplicate", dup_of=b)
    _triage(qb, "reject_duplicate", dup_of=a)
    return (a, qa), (b, qb)


def test_cli_suggested_rejects_keeps_one_copy_of_a_pair_and_can_be_taken_back(kb):
    """Each of a pair was archived because of the other, so search had none left."""
    from kbcli.main import app

    (a, qa), (b, qb) = _dup_pair("both")
    noise, qn = _unverified("both-noise", project="p")
    _triage(qn, "reject_noise")
    for item in (a, b):  # read lately: why the nightly leaves such pairs in this list
        log_access(item, "kb_search")
    seen = runner.invoke(app, ["review", "bulk", "--suggested-rejects"])
    assert "1 item(s) would be archived, 1 folded into the copy that stays" in seen.output
    assert f"(item {a} stays) [read in the last 30 days]" in seen.output
    assert [_status(i) for i in (a, b, noise)] == ["active"] * 3

    res = runner.invoke(app, ["review", "bulk", "--suggested-rejects", "--apply"], input="y\n")
    assert res.exit_code == 0, res.output
    assert "1 archived, 0 error(s), 1 folded, 1 closed as the copy that stays" in res.output
    assert [_status(i) for i in (a, b, noise)] == ["active", "duplicate", "archived"]
    assert [_row(q)[0] for q in (qa, qb, qn)] == [True, True, True]
    assert _row(qb)[1]["auto_resolution"]["by"] == "owner bulk"

    # the nightly applies another verdict before the owner changes their mind
    later, q_later = _unverified("both-later", project="p")
    _triage(q_later, "reject_noise")
    assert review_apply.auto_apply_rejects()["applied_noise"] == 1

    assert res.output.index("undo-auto") < res.output.index("bulk reject:"), "printed first"
    undo = re.search(r"kb (review undo-auto --batch \S+)", res.output).group(1).split()
    back = runner.invoke(app, undo)
    assert back.exit_code == 0, back.output
    assert [_status(i) for i in (a, b, noise)] == ["active"] * 3
    assert [_row(q)[0] for q in (qa, qb, qn)] == [False, False, False]
    assert _status(later) == "archived", "only this run is taken back, not the nightly's"


def test_suggested_rejects_leave_open_what_has_no_safe_answer(kb):
    """No copy may leave a project whose only other copy sits in another one, and an item whose
    twin is already gone is the last copy."""
    (a, qa), (b, qb) = _dup_pair("wall", project_b="other")
    gone, _q = _unverified("wall-gone", project="p")
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (gone,))
    last, q_last = _unverified("wall-last", project="p")
    _triage(q_last, "reject_duplicate", dup_of=gone)
    todo = review_bulk_rejects.plan()
    assert todo.retire == [] and len(todo.winners) == 1
    assert todo.left_open == {
        "the other copy is in another project": 1,
        "the other copy is already gone": 1,
    }
    done = review_bulk_rejects.apply(todo, "run-1")
    assert (done.archived, done.folded, done.kept, done.failed) == (0, 0, 1, 0)
    assert [_status(i) for i in (a, b, last)] == ["active"] * 3
    assert _row(q_last)[0] is False and {_row(qa)[0], _row(qb)[0]} == {True, False}


@pytest.mark.parametrize("copy_first", [False, True])
def test_a_copy_stays_when_its_original_is_noise(kb, copy_first):
    """Folded into an original that the same run archives, both would be gone. The queue order
    decides which row comes first, so both orders count."""
    original, q_original = _unverified("chain-original", project="p")
    if copy_first:  # a later row about the older item
        review.resolve_review(q_original)
    copy, q_copy = _unverified("chain-copy", project="p")
    if copy_first:
        q_original = queue_review(original, "unverified_extraction", {"rejected_count": 0})
    _triage(q_original, "reject_noise")
    _triage(q_copy, "reject_duplicate", dup_of=original)
    todo = review_bulk_rejects.plan()
    assert todo.left_open == {"the other copy is itself rejected as noise": 1}
    done = review_bulk_rejects.apply(todo, "run-1")
    assert (done.archived, done.folded, done.failed) == (1, 0, 0)
    assert (_status(original), _status(copy)) == ("archived", "active")
    assert _row(q_copy)[0] is False


def test_the_preview_counts_what_was_read_lately_and_lists_it_first(kb):
    from kbcli import bulk_cmds
    from kbcli.main import app

    items = []
    for n in range(bulk_cmds.PREVIEW_ROWS + 3):
        item, qid = _unverified(f"many-{n:02}", project="p")
        _triage(qid, "reject_noise")
        items.append(item)
    log_access(items[-1], "kb_search")
    seen = runner.invoke(app, ["review", "bulk", "--suggested-rejects"]).output.splitlines()
    assert "[read in the last 30 days]: note many-22" in seen[0]
    assert "1 of these were read in the last 30 days (listed first)" in seen


def test_a_row_that_is_given_back_keeps_the_owners_veto(kb, monkeypatch):
    """The owner took a fold back: the nightly must never repeat it. A bulk run that cannot
    finish the row (its other copy went away meanwhile) once deleted that mark."""
    (a, _qa), (b, qb) = _dup_pair("veto")
    assert review_apply.auto_apply_rejects()["applied_duplicate"] == 1
    assert review_apply.undo_auto_applied(datetime.now(UTC) - timedelta(hours=1))
    veto = _row(qb)[1]["auto_resolution"]["undone_at"]
    todo = review_bulk_rejects.plan()
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (a,))
    assert review_bulk_rejects.apply(todo, "run-1").failed >= 1
    assert _status(b) == "active" and _row(qb)[1]["auto_resolution"]["undone_at"] == veto
    assert qb not in {r.qid for r in review_apply_rails.candidates()}

    # the same when the change itself fails
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'active' WHERE id = %s", (a,))

    def broken(*_a):
        raise OSError("the database went away")

    monkeypatch.setattr(review_apply.consolidation, "mark_duplicate", broken)
    assert review_bulk_rejects.apply(review_bulk_rejects.plan(), "run-2").folded == 0
    assert _row(qb)[1]["auto_resolution"]["undone_at"] == veto


def test_a_run_that_was_cut_off_can_be_taken_back(kb, monkeypatch):
    """Between the fold and the closing of its row: the item is a duplicate, the row open."""
    (a, _qa), (b, qb) = _dup_pair("cut")

    def cut(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(review_apply.review, "resolve_review", cut)
    with pytest.raises(KeyboardInterrupt):
        review_bulk_rejects.apply(review_bulk_rejects.plan(), "run-1")
    monkeypatch.undo()
    assert (_status(b), _row(qb)[0]) == ("duplicate", False)
    review_auto.close_moot_rows()  # the next nightly closes the row and keeps the stamp
    assert _row(qb)[0] is True and _row(qb)[1]["auto_resolution"]["batch"] == "run-1"
    assert review_apply.undo_auto_applied(batch="run-1") == [qb]
    assert (_status(a), _status(b)) == ("active", "active")


def test_a_cut_right_after_the_claim_keeps_the_owners_veto(kb, monkeypatch):
    (_a, _qa), (b, qb) = _dup_pair("early")
    assert review_apply.auto_apply_rejects()["applied_duplicate"] == 1
    assert review_apply.undo_auto_applied(datetime.now(UTC) - timedelta(hours=1))

    def cut(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(review_apply.consolidation, "mark_duplicate", cut)
    with pytest.raises(KeyboardInterrupt):
        review_bulk_rejects.apply(review_bulk_rejects.plan(), "run-1")
    monkeypatch.undo()
    assert _status(b) == "active" and _row(qb)[0] is False
    assert qb not in {r.qid for r in review_apply_rails.candidates()}


def test_a_limit_does_not_fold_into_what_the_next_run_rejects(kb):
    copy, q_copy = _unverified("limit-copy", project="p")
    original, q_original = _unverified("limit-original", project="p")
    with db.transaction() as conn:  # the original is the older item, its row the later one
        conn.execute("UPDATE items SET created_at = '2026-01-01+00' WHERE id = %s", (original,))
    _triage(q_copy, "reject_duplicate", dup_of=original)
    _triage(q_original, "reject_noise")
    for run in ("run-1", "run-2"):
        review_bulk_rejects.apply(review_bulk_rejects.plan(limit=1), run)
    review_bulk_rejects.apply(review_bulk_rejects.plan(project="p"), "run-3")
    assert (_status(copy), _status(original)) == ("active", "archived")


def test_the_bulk_run_never_works_beside_the_nightly(kb):
    from kbcli.main import app
    from kbworker.consolidate import ADVISORY_KEY

    item, qid = _unverified("locked", project="p")
    _triage(qid, "reject_noise")
    with db.advisory_lock(ADVISORY_KEY) as held:
        assert held
        res = runner.invoke(app, ["review", "bulk", "--suggested-rejects", "--apply"], input="y\n")
    assert res.exit_code == 1 and "nothing written" in res.output
    assert _status(item) == "active" and "undo-auto" not in res.output


def test_the_undo_wants_a_time_or_a_run(kb):
    from kbcli.main import app

    for argv in ([], ["--since", "2026-08-02T00:00:00+00:00", "--batch", "x"]):
        res = runner.invoke(app, ["review", "undo-auto", *argv])
        assert res.exit_code == 1 and "one of the two" in res.output
    with pytest.raises(InvalidOperation):
        review_apply.undo_auto_applied()


def test_cli_bulk_flag_fences(kb):
    from kbcli.main import app

    res = runner.invoke(app, ["review", "bulk", "--suggested-rejects", "--action", "reject"])
    assert res.exit_code == 1, "--suggested-rejects picks its own rows"
    res = runner.invoke(app, ["review", "bulk", "--action", "dismiss", "--apply"])
    assert res.exit_code == 1, "--apply belongs to --suggested-rejects mode"
    res = runner.invoke(app, ["review", "bulk"])
    assert res.exit_code == 1, "no mode chosen"
    res = runner.invoke(app, ["review", "bulk", "--suggested-rejects"])
    assert res.exit_code == 0 and "no pending reject suggestions" in res.output


# --- untriaged pool gauge (val-5) --------------------------------------------


def test_untriaged_pool_size_gauge(kb):
    _a, _qa = _unverified("g-a", project="p")  # never examined
    _b, qb = _unverified("g-b", project="p")
    _triage(qb, "keep")  # currently triaged -> out of the pool
    _c, qc = _unverified("g-c", project="p")
    _triage(qc, "reject_duplicate", dup_of=None)
    with db.transaction() as conn:  # simulate the dead-target re-queue: verdict aside
        conn.execute(
            "UPDATE review_queue SET detail = (detail - 'triage') "
            "|| jsonb_build_object('triage_prior', detail->'triage') WHERE id = %s",
            (qc,),
        )
    counts = review_auto.curation_counts(0)
    assert counts["untriaged_pool_size"] == 2, "the never-examined row + the re-queued row"
    assert counts["never_triaged_open"] == 1, "triage_prior rows were examined once"
    # val-5 keeps the counter NAMES stable; only the docs + the new gauge landed.
    for key in ("eligible_entered_1d", "eligible_left_1d", "eligible_flow_net_1d"):
        assert key in counts
