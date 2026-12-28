"""Automated reject-apply with safety rails + the nightly digest push.

Owner decision 2026-08-02 (kbcore.review_apply): the human apply loop was dead
15 days while 853 reject-suggested items sat live in retrieval, so the machine
now applies reject_noise / reject_duplicate suggestions — behind five rails,
each pinned individually here. Real DB (kb_test via the ``kb`` fixture); the
LLM is never called (triage suggestions are written directly, production-shaped
via review_triage.store_triage), and the only network in the file is a POST at
a dead port to prove push_digest cannot raise.

Everything asserted is a status flip (Invariant 5): nothing is deleted, no
trust is ever raised, and 'keep' is never touched.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest
from typer.testing import CliRunner

from kbcore import (
    consolidation,
    db,
    graph,
    notify,
    review_apply,
    review_apply_rails,
    review_apply_rows,
    review_moot,
    review_rejects,
    review_triage,
)
from kbcore import review as review_mod
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest
from kbcore.items import log_access
from kbcore.review import queue_review
from kbcore.supersede import supersede

runner = CliRunner()


# --- helpers -----------------------------------------------------------------


def _unverified(tag: str, project: str = "p") -> tuple[int, int]:
    """One unverified item + its open unverified_extraction row (the WP-1 shape)."""
    item_id = ingest(project, "note", f"note {tag}", f"body {tag}", trust="unverified", uri=tag)
    return item_id, queue_review(item_id, "unverified_extraction", {"rejected_count": 0})


def _triage(qid: int, action: str, dup_of: int | None = None, days_old: float = 10) -> None:
    """Store a PRODUCTION-SHAPED triage suggestion, then backdate its stamp.

    Backdating the stored ``at`` (kb_test-owned data) is how the cooling-off rail
    is exercised without waiting three days.
    """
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


def _snapshot() -> tuple:
    """Every byte a run could touch, plus the three table counts.

    A dry run is asserted against THIS rather than against the two or three rows a
    test happens to know the ids of — the point of the assertion is that nothing
    ANYWHERE moved, including rows a future write path might reach.
    """
    with db.connect() as conn:
        return (
            conn.execute("SELECT id, resolved, detail FROM review_queue ORDER BY id").fetchall(),
            conn.execute("SELECT id, status, updated_at FROM items ORDER BY id").fetchall(),
            conn.execute("SELECT src_id, rel, dst_id FROM relations ORDER BY id").fetchall(),
            conn.execute(
                "SELECT (SELECT count(*) FROM review_queue), (SELECT count(*) FROM items), "
                "       (SELECT count(*) FROM relations)"
            ).fetchone(),
        )


def _dead_item(tag: str = "dead-canon") -> int:
    """An item retired out-of-band (kb_test-owned) — a PROVABLY dead dup target."""
    item_id = ingest("p", "note", tag, "retired canonical", uri=tag)
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (item_id,))
    return item_id


# --- rail 1: cooling-off -----------------------------------------------------


def test_cooling_rail_holds_fresh_suggestions_and_fails_closed(kb):
    aged, q_aged = _unverified("aged")
    fresh, q_fresh = _unverified("fresh")
    _stampless, q_stampless = _unverified("stampless")
    _triage(q_aged, "reject_noise", days_old=3)  # exactly at the boundary -> applies
    _triage(q_fresh, "reject_noise", days_old=2)  # inside the window -> held
    _triage(q_stampless, "reject_noise")
    with db.transaction() as conn:  # a suggestion with NO 'at' must FAIL CLOSED
        conn.execute(
            "UPDATE review_queue SET detail = detail #- '{triage,at}' WHERE id = %s",
            (q_stampless,),
        )

    counts = review_apply.auto_apply_rejects()
    assert counts["applied_noise"] == 1
    assert counts["skipped_cooling"] == 2
    assert _status(aged) == "archived" and _row(q_aged)[0] is True
    assert _status(fresh) == "active" and _row(q_fresh)[0] is False
    assert _row(q_stampless)[0] is False


def test_cooling_days_is_configurable(kb, monkeypatch):
    item, qid = _unverified("a")
    _triage(qid, "reject_noise", days_old=5)
    monkeypatch.setattr(settings, "kb_auto_apply_cooling_days", 30)
    assert review_apply.auto_apply_rejects()["skipped_cooling"] == 1
    assert _status(item) == "active"
    monkeypatch.setattr(settings, "kb_auto_apply_cooling_days", 1)
    assert review_apply.auto_apply_rejects()["applied_noise"] == 1
    assert _status(item) == "archived"


# --- rail 2: access exclusion ------------------------------------------------


def test_recently_accessed_items_are_left_for_the_human(kb):
    used, q_used = _unverified("used")
    old_use, q_old = _unverified("old-use")
    _triage(q_used, "reject_noise")
    _triage(q_old, "reject_noise")
    log_access(used, "kb_get")
    log_access(old_use, "kb_search")
    with db.transaction() as conn:  # push the second item's recall outside the window
        conn.execute(
            "UPDATE access_log SET ts = now() - interval '90 days' WHERE item_id = %s",
            (old_use,),
        )

    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_accessed"] == 1
    assert counts["applied_noise"] == 1  # a recall 90 days ago does not protect it
    assert _status(used) == "active" and _row(q_used)[0] is False
    assert _status(old_use) == "archived"


@pytest.mark.parametrize(
    "rejects", [review_apply_rails.candidates, review_rejects.list_suggested_rejects]
)
def test_the_access_log_is_read_once_for_all_rows(kb, monkeypatch, rejects):
    """It has no index on item_id: when each row asked it, a thousand rows took 40 s."""
    used, q_used = _unverified("used")
    _unused, q_unused = _unverified("unused")
    for qid in (q_used, q_unused):
        _triage(qid, "reject_noise")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO access_log (item_id, tool) SELECT %s, 't' FROM generate_series(1, 9000)",
            (used,),
        )
        conn.execute("ANALYZE access_log")
    execute, plans = psycopg.Connection.execute, []

    def spy(conn, query, params=None, **kwargs):
        if "access_log" in str(query):
            plans.append(str(execute(conn, f"EXPLAIN (VERBOSE) {query}", params).fetchall()))
        return execute(conn, query, params, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", spy)
    rows = [row if isinstance(row, dict) else row._asdict() for row in rejects()]
    assert [row["accessed"] for row in rows] == [True, False]
    assert len(plans) == 1 and "hashed SubPlan" in plans[0]


# --- rail 3: open contradictions ---------------------------------------------


def _contradiction(a: int, b: int) -> int:
    assert consolidation.record_contradiction(a, b)
    with db.connect() as conn:
        return conn.execute(
            "SELECT id FROM review_queue WHERE reason = 'contradiction' "
            "AND (detail->>'a_id')::bigint = %s",
            (a,),
        ).fetchone()[0]


@pytest.mark.parametrize("side", ["a", "b"])
@pytest.mark.parametrize("action", ["reject_noise", "reject_duplicate"])
def test_a_side_of_an_open_contradiction_is_never_retired(kb, action, side):
    """A correction and the old note sit in a contradiction row that waits for the owner.
    "Duplicate of the old note" retired the correction, and the next sweep closed the row."""
    from kbcli.main import app

    old = ingest("p", "note", "the port", "The API listens on 8080.", uri="old")
    fix, qid = _unverified("fix")
    contra = _contradiction(*((fix, old) if side == "a" else (old, fix)))
    _triage(qid, action, dup_of=old if action == "reject_duplicate" else None)
    untouched = _snapshot()

    counts = review_apply.auto_apply_rejects()
    assert counts == {**dict.fromkeys(review_apply_rails.COUNT_KEYS, 0), "skipped_contested": 1}
    assert _snapshot() == untouched, "no write at all: the row and the item stay as they were"
    out = runner.invoke(app, ["review", "auto-apply", "--dry-run"]).output
    assert "0 accessed, 1 contested, 0 target gone" in out

    review_mod.dismiss(contra)  # the owner settled the pair: the verdict counts again
    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_contested"] == 0
    assert counts["applied_noise"] + counts["applied_duplicate"] == 1
    assert _status(fix) == review_apply_rails.APPLIED_STATUS[action] and _status(old) == "active"


@pytest.mark.parametrize("action", ["reject_noise", "reject_duplicate"])
def test_the_copy_that_carries_a_folded_side_is_never_retired(kb, action):
    """The dedupe folded one side into an older copy. The moot sweep keeps the row open for the
    owner, because that copy was never compared with the other side; it carries the claim now."""
    older = ingest("p", "note", "ports", "An older text about ports.", uri="older")
    copy, qid = _unverified("copy")
    side, _q = _unverified("side")
    other, _q = _unverified("other")
    contra = _contradiction(side, other)
    assert consolidation.mark_duplicate(side, copy)
    _triage(qid, action, dup_of=older if action == "reject_duplicate" else None)

    counts = review_apply.auto_apply_rejects()
    assert counts == {**dict.fromkeys(review_apply_rails.COUNT_KEYS, 0), "skipped_contested": 1}
    assert _status(copy) == "active"
    assert review_moot.close_moot_contradictions() == 0 and _row(contra)[0] is False


def test_a_note_that_took_the_place_of_another_one_is_not_thrown_out(kb):
    """The other one went because this one holds. Nothing would be left of the two. A copy of it
    may still be folded into its original, where the words live on."""
    from kbcli.main import app

    old = ingest("p", "note", "the port", "It listens on 8080.", uri="old")
    heir = _unverified("fix")
    other = ingest("p", "note", "ports", "An older text about ports.", uri="older")
    supersede(old, new_item_id=heir[0], reason="changed")
    _triage(heir[1], "reject_noise")
    counts = review_apply.auto_apply_rejects()
    assert counts == {**dict.fromkeys(review_apply_rails.COUNT_KEYS, 0), "skipped_heir": 1}
    assert _status(heir[0]) == "active" and _row(heir[1])[0] is False
    out = runner.invoke(app, ["review", "auto-apply", "--dry-run"]).output
    assert "1 in the place of another note" in out

    _triage(heir[1], "reject_duplicate", dup_of=other)
    assert review_apply.auto_apply_rejects()["applied_duplicate"] == 1


def test_nor_the_copy_that_it_was_folded_into(kb):
    """Then the words of all three live on in that one."""
    old = ingest("p", "note", "the port", "The API listens on 8080.", uri="old")
    fix, copy = _unverified("fix")[0], _unverified("copy")
    supersede(old, new_item_id=fix, reason="changed")
    assert consolidation.mark_duplicate(fix, copy[0])
    _triage(copy[1], "reject_noise")
    assert review_apply.auto_apply_rejects()["skipped_heir"] == 1
    assert _status(copy[0]) == "active"


def test_the_wall_blocked_close_leaves_a_contested_row_open_too(kb):
    """It closes exactly the rows that the run counts as cross-project."""
    elsewhere = ingest("other", "note", "canonical", "the surviving body", uri="x-canon")
    old = ingest("p", "note", "the port", "The API listens on 8080.", uri="old")
    fix, qid = _unverified("fix")
    contra = _contradiction(old, fix)
    _triage(qid, "reject_duplicate", dup_of=elsewhere)
    assert review_apply.auto_apply_rejects()["skipped_contested"] == 1
    assert review_rejects.close_wall_blocked_rows() == 0 and _row(qid)[0] is False
    review_mod.dismiss(contra)
    assert review_apply.auto_apply_rejects()["skipped_cross_project"] == 1
    assert review_rejects.close_wall_blocked_rows() == 1


# --- rail 4: dup-target liveness --------------------------------------------


def test_duplicate_applies_against_a_live_canonical(kb):
    canonical = ingest("p", "note", "canonical", "the surviving body", uri="canon")
    dup, qid = _unverified("dup")
    _triage(qid, "reject_duplicate", dup_of=canonical)

    counts = review_apply.auto_apply_rejects()
    assert counts == {**dict.fromkeys(review_apply_rails.COUNT_KEYS, 0), "applied_duplicate": 1}
    assert _status(dup) == "duplicate"  # NOT archived — the manual path's flip
    assert _status(canonical) == "active"
    resolved, detail = _row(qid)
    assert resolved is True
    assert detail["auto_resolution"]["dup_of"] == canonical
    with db.connect() as conn:  # mark_duplicate's audit edge rode along
        assert (
            conn.execute(
                "SELECT count(*) FROM relations WHERE src_id = %s AND rel = 'derived_from' "
                "AND dst_id = %s",
                (dup, canonical),
            ).fetchone()[0]
            == 1
        )


def test_dead_or_missing_dup_targets_are_skipped(kb):
    """PROVABLY dead = the target item is retired or does not exist. A row with NO
    target at all is a different fact (nothing died — the verdict never named
    anything), so it is unresolvable rather than gone; see the test below."""
    gone = ingest("p", "note", "gone", "retired canonical", uri="gone")
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (gone,))
    a, qa = _unverified("a")
    b, qb = _unverified("b")
    c, qc = _unverified("c")
    _triage(qa, "reject_duplicate", dup_of=gone)  # target not active
    _triage(qb, "reject_duplicate", dup_of=10_000_000)  # target does not exist
    _triage(qc, "reject_duplicate", dup_of=None)  # no target at all

    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_target_gone"] == 2
    assert counts["skipped_unresolvable_target"] == 1
    assert counts["applied_duplicate"] == 0
    for item, qid in ((a, qa), (b, qb), (c, qc)):
        assert _status(item) == "active" and _row(qid)[0] is False


def test_summary_targets_and_self_reference_are_refused(kb):
    """A LIVE summary / self-reference is refusable FOREVER, not dead: re-triage
    would return the same unappliable verdict, which is the livelock. It counts
    as unresolvable and is never stamped 'dup_target_dead' — the target is alive."""
    summ = ingest("p", "summary", "rollup", "a consolidation summary", uri="summ")
    a, qa = _unverified("a")
    b, qb = _unverified("b")
    _triage(qa, "reject_duplicate", dup_of=summ)  # unstable canonical
    _triage(qb, "reject_duplicate", dup_of=b)  # duplicate of itself

    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_unresolvable_target"] == 2
    assert counts["skipped_target_gone"] == 0 and counts["applied_duplicate"] == 0
    assert counts["triage_invalidated"] == 0, "an ALIVE target is never re-queued"
    assert _status(a) == "active" and _status(b) == "active"
    for qid in (qa, qb):
        resolved, detail = _row(qid)
        assert resolved is False, "the row stays open for the owner, like the manual path"
        assert detail["triage"]["action"] == "reject_duplicate", "the verdict is retained"
        assert "auto_resolution" not in detail and "triage_prior" not in detail


def test_reciprocal_pair_never_retires_both_ends(kb):
    """KB gotcha 958: A dup-of B AND B dup-of A must not retire BOTH."""
    a, qa = _unverified("a")  # ingested first -> oldest -> the item_ranks canonical
    b, qb = _unverified("b")
    _triage(qa, "reject_duplicate", dup_of=b)
    _triage(qb, "reject_duplicate", dup_of=a)

    counts = review_apply.auto_apply_rejects()
    assert counts["applied_duplicate"] == 1
    # SPLIT (design review #2, KB 16601): the winner A is its own fact now, no
    # longer conflated with genuinely-dead targets in skipped_target_gone.
    assert counts["skipped_cluster_winner"] == 1
    assert counts["skipped_target_gone"] == 0
    assert _status(a) == "active"  # the cluster canonical survives
    assert _status(b) == "duplicate"
    # BEHAVIOR REVERSAL (design review #2, KB 16601 — flagged for owner sign-off):
    # the survivor's OWN row previously stayed open forever; it now CLOSES with the
    # MANUAL path's disposition (note='cluster_winner', no item touched, no trust
    # change) under its own stamp kind, which is what makes the close UNDOABLE.
    assert counts["cluster_winners_closed"] == 1
    assert counts["cluster_winner_remaining"] == 0
    resolved_a, detail_a = _row(qa)
    assert resolved_a is True
    assert detail_a["auto_resolution"]["kind"] == "cluster_winner_closed"
    assert detail_a["auto_resolution"]["note"] == "cluster_winner"
    assert _row(qb)[1]["auto_resolution"]["dup_of"] == a


# --- triage-invalidation for provably-dead dup targets (design review #2) -----
# A reject_duplicate whose dup_of is provably dead can never apply, yet reject_*
# rows are quiet-expiry-exempt — so auto-apply re-counted them skipped_target_gone
# every night forever (324 -> 433, monotone; KB 16601). They are now re-queued for
# a fresh triage verdict instead: a status flip on the ROW only (Inv 5), no item
# touched, no trust change (Inv 4/10).


def test_dead_dup_target_row_is_invalidated_and_requeued(kb):
    dead = ingest("p", "note", "dead-canon", "retired canonical", uri="dead-canon")
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (dead,))
    plain, q_plain = _unverified("plain")  # an ordinary untriaged row, to prove ordering
    victim, q_victim = _unverified("victim")
    _triage(q_victim, "reject_duplicate", dup_of=dead)

    counts = review_apply.auto_apply_rejects()
    assert counts["applied_duplicate"] == 0  # nothing retired
    assert counts["skipped_target_gone"] == 1  # still counted a dead target ...
    assert counts["triage_invalidated"] == 1  # ... and re-queued
    assert _status(victim) == "active"  # item untouched — the flip is on the row only

    resolved, detail = _row(q_victim)
    assert resolved is False  # NOT a resolution — the row reopens for re-triage
    assert "triage" not in detail  # the stale suggestion is dropped ...
    assert detail["triage_prior"]["action"] == "reject_duplicate"  # ... but preserved
    assert detail["auto_resolution"]["kind"] == "triage_invalidated"
    assert detail["auto_resolution"]["reason"] == "dup_target_dead"
    assert detail["priority"]["reason"] == "dup_target_dead"  # front-of-queue OBJECT

    # It re-enters pending_triage AT THE FRONT (priority DESC), ahead of q_plain.
    pending = [r["queue_id"] for r in review_triage.pending_triage(10)]
    assert pending[0] == q_victim and q_plain in pending


def test_invalidation_hits_dead_targets_only_not_live_ones(kb):
    live_canon = ingest("p", "note", "live-canon", "surviving body", uri="live-canon")
    dead_canon = ingest("p", "note", "dead-canon", "retired body", uri="dead-canon")
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (dead_canon,))
    live_dup, q_live = _unverified("live-dup")
    dead_dup, q_dead = _unverified("dead-dup")
    _triage(q_live, "reject_duplicate", dup_of=live_canon)
    _triage(q_dead, "reject_duplicate", dup_of=dead_canon)

    counts = review_apply.auto_apply_rejects()
    assert counts["applied_duplicate"] == 1  # the LIVE-target row retired
    assert counts["triage_invalidated"] == 1  # the DEAD-target row re-queued
    assert counts["skipped_target_gone"] == 1

    # LIVE-target row: applied + resolved, never touched by invalidation.
    resolved, detail = _row(q_live)
    assert resolved is True and _status(live_dup) == "duplicate"
    assert detail["auto_resolution"]["kind"] == "auto_applied_reject"
    assert "triage_prior" not in detail and "priority" not in detail

    # DEAD-target row: invalidated, still open, item untouched.
    resolved, detail = _row(q_dead)
    assert resolved is False and _status(dead_dup) == "active"
    assert detail["auto_resolution"]["kind"] == "triage_invalidated"
    assert "triage" not in detail and detail["triage_prior"]["action"] == "reject_duplicate"


def test_triage_invalidate_cap_and_kill_switch(kb, monkeypatch):
    dead = ingest("p", "note", "dead-canon", "retired", uri="dead-canon")
    with db.transaction() as conn:
        conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (dead,))
    qids = []
    for n in range(3):
        _item, qid = _unverified(f"d{n}")
        _triage(qid, "reject_duplicate", dup_of=dead)
        qids.append(qid)

    # kill switch: 0 invalidates nothing — the rows stay dead targets, untouched.
    monkeypatch.setattr(settings, "kb_triage_invalidate_cap", 0)
    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_target_gone"] == 3 and counts["triage_invalidated"] == 0
    for qid in qids:
        _resolved, detail = _row(qid)
        assert "triage" in detail and "triage_prior" not in detail

    # cap 2: two re-queued this run; all three still COUNTED as dead targets.
    monkeypatch.setattr(settings, "kb_triage_invalidate_cap", 2)
    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_target_gone"] == 3 and counts["triage_invalidated"] == 2
    assert sum("triage_prior" in _row(q)[1] for q in qids) == 2

    # next run mops up the last one (the re-queued two dropped out of candidates).
    counts = review_apply.auto_apply_rejects()
    assert counts["triage_invalidated"] == 1
    assert all("triage_prior" in _row(q)[1] for q in qids)


# --- the livelock (review wfulfrf33) -----------------------------------------
# invalidate -> re-triage -> the same unappliable verdict -> invalidate ... with
# the row priority-stamped to the FRONT of the triage queue each lap and a cycle
# period of the 3-day cooling rail. Two independent stops, both pinned here: a
# LIVE refusable target is never re-queued at all, and a DEAD one is re-queued
# exactly once before the row is stamped terminal.


def test_a_live_refusable_target_cycles_zero_times(kb):
    """A summary dup_of is ALIVE, so re-triage would return the same verdict
    forever. It is therefore never invalidated — not once — and the row keeps its
    verdict for the owner instead of being re-queued behind a lie."""
    summ = ingest("p", "summary", "rollup", "a consolidation summary", uri="summ")
    item, qid = _unverified("live-summary-target")
    _triage(qid, "reject_duplicate", dup_of=summ)

    for _lap in range(3):  # three nights in a row must change nothing at all
        counts = review_apply.auto_apply_rejects()
        assert counts["skipped_unresolvable_target"] == 1
        assert counts["triage_invalidated"] == 0, "an alive target was re-queued"
        assert counts["triage_unresolvable"] == 0, "an alive target is not a dead one"
        resolved, detail = _row(qid)
        assert resolved is False and "triage_prior" not in detail
        assert detail["triage"]["dup_of"] == summ
        assert "priority" not in detail, "never front-of-queue: there is nothing to re-ask"
    assert _status(item) == "active" and _status(summ) == "active"
    # ... and it never re-enters the triage queue, so the 14B never sees it again.
    assert qid not in [r["queue_id"] for r in review_triage.pending_triage(50)]


def test_a_dead_target_is_re_queued_once_then_stamped_terminal(kb):
    """LAP 1 re-queues (the deadlock-breaker). LAP 2 — triage came back naming the
    SAME dead target — is where the old code started the loop; the row is stamped
    terminal instead, keeps its verdict, and stays open for the owner."""
    dead = _dead_item()
    victim, qid = _unverified("victim")
    _triage(qid, "reject_duplicate", dup_of=dead)

    first = review_apply.auto_apply_rejects()
    assert first["triage_invalidated"] == 1 and first["triage_unresolvable"] == 0
    assert _row(qid)[1]["triage_prior"]["dup_of"] == dead

    _triage(qid, "reject_duplicate", dup_of=dead)  # the deterministic re-verdict

    second = review_apply.auto_apply_rejects()
    assert second["triage_invalidated"] == 0, "a second re-queue IS the livelock"
    assert second["triage_unresolvable"] == 1
    assert second["skipped_target_gone"] == 1, "still counted as the dead target it is"
    resolved, detail = _row(qid)
    assert resolved is False, "terminal for the machine is still open for the owner"
    assert detail["triage"]["action"] == "reject_duplicate", "the verdict is retained"
    assert detail["auto_resolution"]["kind"] == "triage_unresolvable"
    assert _status(victim) == "active", "no item was touched on either lap"

    stamped_at = detail["auto_resolution"]["at"]
    third = review_apply.auto_apply_rejects()
    assert third["triage_invalidated"] == 0 and third["triage_unresolvable"] == 1
    assert _row(qid)[1]["auto_resolution"]["at"] == stamped_at, "terminal rows are not re-written"
    assert qid not in [r["queue_id"] for r in review_triage.pending_triage(50)]


def test_a_fresh_verdict_naming_a_DIFFERENT_dead_target_re_queues_again(kb):
    """The memory is per-TARGET, not "this row was invalidated once": a genuinely
    new verdict (a different target that has since died) is still worth one lap."""
    first_dead, second_dead = _dead_item("dead-one"), _dead_item("dead-two")
    _victim, qid = _unverified("moving-target")
    _triage(qid, "reject_duplicate", dup_of=first_dead)
    assert review_apply.auto_apply_rejects()["triage_invalidated"] == 1

    _triage(qid, "reject_duplicate", dup_of=second_dead)
    counts = review_apply.auto_apply_rejects()
    assert counts["triage_invalidated"] == 1 and counts["triage_unresolvable"] == 0


# --- the two jurisdiction walls (FIX 2) --------------------------------------
# A triage suggestion could name an item of any project (stored ones still do), so
# auto-apply could retire one side of a pair the owner-invoked wave-3 linker had
# certified as "both stay active".


def test_a_cross_project_retirement_is_refused(kb):
    """Cross-project sameness is the LINKER's jurisdiction (twin_crossproject:5-22)
    and the same-project dedupe verdict is settled. The machine counts and stands
    down; the row stays open, where `kb review apply-triage` can still take it."""
    canonical = ingest("other", "note", "canonical", "the surviving body", uri="x-canon")
    dup, qid = _unverified("x-dup", project="p")
    _triage(qid, "reject_duplicate", dup_of=canonical)

    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_cross_project"] == 1
    assert counts["applied_duplicate"] == 0
    assert counts["skipped_target_gone"] == 0, "the target is alive and fine — just elsewhere"
    assert _status(dup) == "active" and _status(canonical) == "active"
    resolved, detail = _row(qid)
    assert resolved is False and "auto_resolution" not in detail


def test_a_pair_the_twin_linker_already_joined_is_never_retired(kb):
    """An `alternative_to` edge IS the linker's ruling on exactly this pair, so it
    refuses the retirement on its own — in either direction, and even inside one
    project, where no project wall would have caught it."""
    same_canon = ingest("p", "note", "same-canon", "surviving body", uri="same-canon")
    same_dup, q_same = _unverified("same-dup", project="p")
    graph.link(same_dup, "alternative_to", same_canon)

    rev_canon = ingest("p", "note", "rev-canon", "surviving body two", uri="rev-canon")
    rev_dup, q_rev = _unverified("rev-dup", project="p")
    graph.link(rev_canon, "alternative_to", rev_dup)  # stored the OTHER way round

    cross_canon = ingest("other", "note", "cross-canon", "surviving body three", uri="x2-canon")
    cross_dup, q_cross = _unverified("cross-dup", project="p")
    graph.link(cross_dup, "alternative_to", cross_canon)

    for qid, canon in ((q_same, same_canon), (q_rev, rev_canon), (q_cross, cross_canon)):
        _triage(qid, "reject_duplicate", dup_of=canon)

    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_linked_alternative"] == 3
    assert counts["applied_duplicate"] == 0
    # The linked cross-project pair counts under the MORE SPECIFIC wall, not both.
    assert counts["skipped_cross_project"] == 0
    for item in (same_dup, rev_dup, cross_dup, same_canon, rev_canon, cross_canon):
        assert _status(item) == "active"
    for qid in (q_same, q_rev, q_cross):
        assert _row(qid)[0] is False


def test_a_linked_item_is_protected_even_when_it_retires_onto_a_THIRD_item(kb):
    """The wall is about the ITEM, not about which target it happens to retire onto.
    Cluster-canonicalization can retarget a row at a third item, and a
    target-only check would walk straight around the linker's ruling: the pair's
    A side would leave retrieval while the linker's edge said both stay active."""
    twin = ingest("other", "gotcha", "the same gotcha", "captured twice", uri="x-twin")
    canonical = ingest("p", "note", "third", "an unrelated same-project canonical", uri="third")
    dup, qid = _unverified("linked-elsewhere", project="p")
    graph.link(dup, "alternative_to", twin)  # certified: BOTH stay active
    _triage(qid, "reject_duplicate", dup_of=canonical)  # retires onto neither of them

    counts = review_apply.auto_apply_rejects()
    assert counts["skipped_linked_alternative"] == 1
    assert counts["applied_duplicate"] == 0
    assert _status(dup) == "active" and _status(twin) == "active"
    assert _row(qid)[0] is False


def test_the_walls_do_not_touch_an_ordinary_same_project_duplicate(kb):
    """The rails' own control: neither wall fires on the case auto-apply exists for."""
    canonical = ingest("p", "note", "canonical", "the surviving body", uri="ok-canon")
    dup, qid = _unverified("ok-dup", project="p")
    _triage(qid, "reject_duplicate", dup_of=canonical)

    counts = review_apply.auto_apply_rejects()
    assert counts["applied_duplicate"] == 1
    assert counts["skipped_cross_project"] == 0 and counts["skipped_linked_alternative"] == 0
    assert _status(dup) == "duplicate"


# --- rail 5: state guard (raced by a human) ----------------------------------


def test_rows_raced_by_a_human_are_skipped_silently(kb, monkeypatch):
    """A human acting between selection and apply wins, and is counted NOWHERE."""
    keep_item, q_keep = _unverified("raced-row")
    promoted, q_promoted = _unverified("raced-trust")
    archived, q_archived = _unverified("raced-status")
    survivor, q_survivor = _unverified("survivor")
    for qid in (q_keep, q_promoted, q_archived, q_survivor):
        _triage(qid, "reject_noise")

    real = review_apply.plan_run

    def race(cooling_days, counts):
        plan = real(cooling_days, counts)
        review_mod.dismiss(q_keep)  # human closed the row
        review_mod.promote(q_promoted)  # human raised trust (row closes too)
        with db.transaction() as conn:  # human archived the item another way
            conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (archived,))
        return plan

    monkeypatch.setattr(review_apply, "plan_run", race)
    counts = review_apply.auto_apply_rejects()
    assert counts["applied_noise"] == 1  # only the survivor
    assert counts["skipped_cooling"] == 0
    assert counts["skipped_accessed"] == 0
    assert counts["skipped_target_gone"] == 0
    assert _status(keep_item) == "active"
    assert _status(promoted) == "active"
    assert _status(survivor) == "archived"
    # The human's own stamp stands: the machine never overwrote it with its own.
    assert _row(q_keep)[1]["auto_resolution"]["kind"] == "dismissed"
    assert "auto_resolution" not in _row(q_archived)[1]  # never stamped by the machine
    assert _row(q_archived)[0] is False  # left open for the moot sweep


def test_verified_knowledge_is_out_of_scope(kb):
    """Only unverified extractions are auto-appliable; trust is never lowered either."""
    item = ingest("p", "note", "verified", "trusted body", uri="v")
    qid = queue_review(item, "unverified_extraction", {})
    _triage(qid, "reject_noise")
    counts = review_apply.auto_apply_rejects()
    assert counts["applied_noise"] == 0 and counts["eligible_remaining"] == 0
    assert _status(item) == "active" and _row(qid)[0] is False


# --- 'keep' is never auto-applied (regression pin) ---------------------------


def test_keep_suggestions_are_never_touched(kb):
    item, qid = _unverified("keeper")
    _triage(qid, "keep", days_old=400)
    counts = review_apply.auto_apply_rejects()
    assert counts == dict.fromkeys(review_apply_rails.COUNT_KEYS, 0)
    assert _status(item) == "active" and _row(qid)[0] is False
    assert "keep" not in review_apply_rails.AUTO_APPLY_ACTIONS


# --- cap + eligible_remaining ------------------------------------------------


def test_cap_bounds_the_run_and_reports_the_remainder(kb):
    items = []
    for n in range(5):
        item, qid = _unverified(f"n{n}")
        _triage(qid, "reject_noise")
        items.append(item)

    first = review_apply.auto_apply_rejects(cap=2)
    assert first["applied_noise"] == 2 and first["eligible_remaining"] == 3
    assert [_status(i) for i in items] == ["archived", "archived", "active", "active", "active"]

    second = review_apply.auto_apply_rejects(cap=2)
    assert second["applied_noise"] == 2 and second["eligible_remaining"] == 1
    third = review_apply.auto_apply_rejects()  # config default 300
    assert third["applied_noise"] == 1 and third["eligible_remaining"] == 0
    assert all(_status(i) == "archived" for i in items)
    assert review_apply.auto_apply_rejects()["applied_noise"] == 0  # idempotent


def test_cap_defaults_to_config_and_zero_applies_nothing(kb, monkeypatch):
    item, qid = _unverified("a")
    _triage(qid, "reject_noise")
    assert review_apply.auto_apply_rejects(cap=0) == {
        **dict.fromkeys(review_apply_rails.COUNT_KEYS, 0),
        "eligible_remaining": 1,
    }
    assert _status(item) == "active"
    monkeypatch.setattr(settings, "kb_auto_apply_cap", 1)
    assert review_apply.auto_apply_rejects()["applied_noise"] == 1


def test_kill_switch_returns_zeros_without_touching_the_db(kb, monkeypatch):
    item, qid = _unverified("a")
    _triage(qid, "reject_noise")
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", False)
    monkeypatch.setattr(review_apply, "plan_run", _no_db)
    assert review_apply.auto_apply_rejects() == dict.fromkeys(review_apply_rails.COUNT_KEYS, 0)
    assert _status(item) == "active" and _row(qid)[0] is False


def _no_db(*_a, **_kw):
    raise AssertionError("kill switch must not query the database")


# --- dry run -----------------------------------------------------------------


def test_dry_run_writes_nothing_on_the_three_row_only_paths(kb):
    """The winner close, the dead-target re-queue and the terminal stamp are all
    WRITES, and none of them goes through _apply_one's dry-run branch. Asserted by
    whole-table snapshot + row counts, so a fourth write path added later cannot
    slip past a test that only re-reads the rows it seeded."""
    dead = _dead_item()
    a, qa = _unverified("dry-a")  # a reciprocal pair: one retirement + one winner
    b, qb = _unverified("dry-b")
    _triage(qa, "reject_duplicate", dup_of=b)
    _triage(qb, "reject_duplicate", dup_of=a)
    _fresh, q_fresh = _unverified("dry-fresh")
    _triage(q_fresh, "reject_duplicate", dup_of=dead)
    _repeat, q_repeat = _unverified("dry-repeat")  # already round once -> terminal path
    _triage(q_repeat, "reject_duplicate", dup_of=dead)
    assert review_apply_rows.invalidate_dead_dup(q_repeat)
    _triage(q_repeat, "reject_duplicate", dup_of=dead)

    before = _snapshot()
    counts = review_apply.auto_apply_rejects(dry_run=True)

    assert counts["applied_duplicate"] == 1, "the retirement was planned"
    assert counts["cluster_winners_closed"] == 1, "the winner close was planned"
    assert counts["triage_invalidated"] == 1, "the re-queue was planned"
    assert counts["triage_unresolvable"] == 1, "the terminal stamp was planned"
    assert _snapshot() == before, "a dry run wrote to the database"
    assert _status(a) == "active" and _status(b) == "active"
    assert _row(qa)[0] is False and _row(qb)[0] is False


# --- cluster-winner governance: cap, undo, veto (FIX 3) ----------------------
# A winner close retires nothing, but it DOES dispose of a row, and every surface
# (CLI, DATA_FLOW, the KB record) advertises auto-apply as reversible. So it is
# stamped with its own kind, bounded by the run's blast-radius cap, and undoable.


def test_the_cap_covers_cluster_winner_closes_too(kb):
    a, qa = _unverified("cap-a")  # ingested first -> the item_ranks canonical
    b, qb = _unverified("cap-b")
    _triage(qa, "reject_duplicate", dup_of=b)
    _triage(qb, "reject_duplicate", dup_of=a)

    counts = review_apply.auto_apply_rejects(cap=1)
    assert counts["applied_duplicate"] == 1, "the retirement spent the whole cap"
    assert counts["skipped_cluster_winner"] == 1
    assert counts["cluster_winners_closed"] == 0
    assert counts["cluster_winner_remaining"] == 1, "and the remainder is reported"
    assert _row(qa)[0] is False, "the winner's row is still open — the cap held"
    assert _status(a) == "active" and _status(b) == "duplicate"


def test_cluster_winner_closes_are_undoable_and_the_undo_vetoes_them(kb):
    a, qa = _unverified("undo-win-a")
    b, qb = _unverified("undo-win-b")
    _triage(qa, "reject_duplicate", dup_of=b)
    _triage(qb, "reject_duplicate", dup_of=a)
    since = datetime.now(UTC) - timedelta(seconds=1)

    counts = review_apply.auto_apply_rejects()
    assert counts["cluster_winners_closed"] == 1 and counts["applied_duplicate"] == 1
    assert _row(qa)[1]["auto_resolution"]["kind"] == "cluster_winner_closed"

    assert review_apply.undo_auto_applied(since, dry_run=True) == [qa, qb]
    assert _row(qa)[0] is True, "the dry run wrote nothing"

    assert review_apply.undo_auto_applied(since) == [qa, qb]
    resolved, detail = _row(qa)
    assert resolved is False, "the winner's row reopened"
    assert _status(a) == "active", "no item state was ever touched by the close, or by its undo"
    assert detail["auto_resolution"]["kind"] == "cluster_winner_closed"  # history kept
    assert detail["auto_resolution"]["undone_at"]
    assert _status(b) == "active", "the retirement in the same batch reversed as before"

    # THE VETO: tonight's run must not silently re-close what the owner reopened.
    assert review_apply.auto_apply_rejects() == dict.fromkeys(review_apply_rails.COUNT_KEYS, 0)
    assert _row(qa)[0] is False and _row(qb)[0] is False
    assert review_apply.undo_auto_applied(since) == []  # idempotent


def test_dry_run_reports_but_changes_nothing(kb):
    canonical = ingest("p", "note", "canonical", "surviving body", uri="canon")
    noise, q_noise = _unverified("noise")
    dup, q_dup = _unverified("dup")
    fresh, q_fresh = _unverified("fresh")
    _triage(q_noise, "reject_noise")
    _triage(q_dup, "reject_duplicate", dup_of=canonical)
    _triage(q_fresh, "reject_noise", days_old=0)

    counts = review_apply.auto_apply_rejects(dry_run=True)
    assert counts["applied_noise"] == 1 and counts["applied_duplicate"] == 1
    assert counts["skipped_cooling"] == 1
    for item, qid in ((noise, q_noise), (dup, q_dup), (fresh, q_fresh)):
        assert _status(item) == "active"
        resolved, detail = _row(qid)
        assert resolved is False and "auto_resolution" not in detail


# --- the stamp ---------------------------------------------------------------


def test_applied_rows_carry_a_full_undo_stamp(kb):
    canonical = ingest("p", "note", "canonical", "surviving body", uri="canon")
    _noise, q_noise = _unverified("noise")
    _dup, q_dup = _unverified("dup")
    _triage(q_noise, "reject_noise")
    _triage(q_dup, "reject_duplicate", dup_of=canonical)
    before = datetime.now(UTC)

    review_apply.auto_apply_rejects()

    noise_stamp = _row(q_noise)[1]["auto_resolution"]
    dup_stamp = _row(q_dup)[1]["auto_resolution"]
    assert set(noise_stamp) == {"kind", "action", "at", "cooling_days", "batch"}
    assert set(dup_stamp) == {"kind", "action", "at", "cooling_days", "batch", "dup_of"}
    assert noise_stamp["kind"] == dup_stamp["kind"] == "auto_applied_reject"
    assert noise_stamp["action"] == "reject_noise"
    assert dup_stamp["action"] == "reject_duplicate" and dup_stamp["dup_of"] == canonical
    assert noise_stamp["cooling_days"] == 3
    assert noise_stamp["batch"] == dup_stamp["batch"]  # one run stamp for the batch
    assert datetime.fromisoformat(noise_stamp["at"]) >= before
    assert _row(q_noise)[1]["rejected_count"] == 0  # jsonb merge kept prior detail
    assert _row(q_noise)[1]["triage"]["action"] == "reject_noise"


# --- undo --------------------------------------------------------------------


def test_undo_restores_items_reopens_rows_and_vetoes_reapply(kb):
    canonical = ingest("p", "note", "canonical", "surviving body", uri="canon")
    noise, q_noise = _unverified("noise")
    dup, q_dup = _unverified("dup")
    _triage(q_noise, "reject_noise")
    _triage(q_dup, "reject_duplicate", dup_of=canonical)
    since = datetime.now(UTC) - timedelta(seconds=1)
    assert review_apply.auto_apply_rejects()["applied_noise"] == 1

    assert review_apply.undo_auto_applied(since, dry_run=True) == [q_noise, q_dup]
    assert _status(noise) == "archived"  # dry run wrote nothing

    assert review_apply.undo_auto_applied(since) == [q_noise, q_dup]
    assert _status(noise) == "active" and _status(dup) == "active"
    for qid in (q_noise, q_dup):
        resolved, detail = _row(qid)
        assert resolved is False  # row reopened
        assert detail["auto_resolution"]["undone_at"]  # stamp annotated
        assert detail["auto_resolution"]["kind"] == "auto_applied_reject"  # history kept

    # THE VETO: tonight's run must not silently re-apply what the owner reversed.
    assert review_apply.auto_apply_rejects() == dict.fromkeys(review_apply_rails.COUNT_KEYS, 0)
    assert _status(noise) == "active" and _status(dup) == "active"
    assert review_apply.undo_auto_applied(since) == []  # idempotent


def test_undo_is_bounded_by_since_and_by_the_status_it_set(kb):
    old, q_old = _unverified("old")
    later, q_later = _unverified("later")
    human, q_human = _unverified("human")
    for qid in (q_old, q_later, q_human):
        _triage(qid, "reject_noise")
    assert review_apply.auto_apply_rejects(cap=1)["applied_noise"] == 1  # only `old`
    cutoff = datetime.now(UTC)
    assert review_apply.auto_apply_rejects()["applied_noise"] == 2

    with db.transaction() as conn:  # a human retired this one further, after the fact
        conn.execute("UPDATE items SET status = 'superseded' WHERE id = %s", (human,))

    undone = review_apply.undo_auto_applied(cutoff)
    assert undone == [q_later, q_human]  # the pre-cutoff batch is untouched
    assert _status(old) == "archived"
    assert _status(later) == "active"
    assert _status(human) == "superseded"  # never resurrected from a human's status
    assert _row(q_human)[0] is False  # the row still reopens for the human to see


def test_undo_requires_an_aware_timestamp(kb):
    with pytest.raises(InvalidOperation):
        review_apply.undo_auto_applied(datetime(2026, 8, 1))  # noqa: DTZ001 — the point


# --- CLI ---------------------------------------------------------------------


def test_cli_auto_apply_and_undo_auto(kb):
    item, qid = _unverified("cli")
    _triage(qid, "reject_noise")
    from kbcli.main import app

    dry = runner.invoke(app, ["review", "auto-apply", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "would apply: 1 noise" in dry.output
    assert _status(item) == "active"

    since = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    res = runner.invoke(app, ["review", "auto-apply", "--cap", "5"])
    assert res.exit_code == 0, res.output
    assert "applied: 1 noise, 0 duplicate" in res.output
    assert "eligible remaining: 0" in res.output
    # ADD-only surfacing of the new facts (review wfulfrf33): the two jurisdiction
    # walls and the cluster-winner split are visible to whoever runs this by hand.
    assert "0 unresolvable, 0 cross-project, 0 linked" in res.output
    assert "cluster winners: 0 (0 closed, 0 left for the next run)" in res.output
    assert _status(item) == "archived"

    undo = runner.invoke(app, ["review", "undo-auto", "--since", since])
    assert undo.exit_code == 0, undo.output
    assert f"reversed 1 auto-applied row(s): {qid}" in undo.output
    assert _status(item) == "active" and _row(qid)[0] is False

    bad = runner.invoke(app, ["review", "undo-auto", "--since", "yesterday"])
    assert bad.exit_code == 1
    naive = runner.invoke(app, ["review", "undo-auto", "--since", "2026-08-01T00:00:00"])
    assert naive.exit_code == 1


# --- notify.push_digest ------------------------------------------------------


def test_push_digest_never_raises_on_connection_failure(monkeypatch, caplog):
    """A dead channel must be a False, not an exception — the nightly still ran."""
    monkeypatch.setattr(settings, "kb_notify_url", "http://127.0.0.1:1")
    monkeypatch.setattr(settings, "kb_notify_topic", "kb-nightly")
    monkeypatch.setattr(settings, "kb_notify_token", "tk_0000000000notarealtoken")
    with caplog.at_level(logging.WARNING):
        assert notify.push_digest(["auto-apply: 12 applied"]) is False
    assert "tk_0000000000notarealtoken" not in caplog.text


def test_push_digest_is_off_without_a_channel(monkeypatch):
    monkeypatch.setattr(settings, "kb_notify_url", "")
    monkeypatch.setattr(settings, "kb_notify_topic", "")

    def boom(*_a, **_kw):
        raise AssertionError("unconfigured push must not hit the network")

    monkeypatch.setattr(httpx, "post", boom)
    assert notify.push_digest(["something"]) is False
    monkeypatch.setattr(settings, "kb_notify_url", "https://ntfy.example")
    monkeypatch.setattr(settings, "kb_notify_topic", "kb-nightly")
    assert notify.push_digest([]) is False  # nothing to say
    assert notify.push_digest(["", "   "]) is False


def test_push_digest_posts_the_digest_with_a_header_token(monkeypatch):
    monkeypatch.setattr(settings, "kb_notify_url", "https://ntfy.example/")
    monkeypatch.setattr(settings, "kb_notify_topic", "kb-nightly")
    monkeypatch.setattr(settings, "kb_notify_token", "tk_0000000000notarealtoken")
    seen: dict = {}

    def fake_post(url, **kw):
        seen.update(url=url, **kw)
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    assert notify.push_digest(["auto-apply: 12 applied", "backlog: 41 left"]) is True
    assert seen["url"] == "https://ntfy.example/kb-nightly"
    assert seen["content"] == b"auto-apply: 12 applied\nbacklog: 41 left"
    assert seen["headers"]["Title"] == "KB nightly"
    assert seen["headers"]["Authorization"] == "Bearer tk_0000000000notarealtoken"
    assert seen["timeout"] == notify.PUSH_TIMEOUT

    # A 4xx/5xx is a failure, not a silent success.
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, **kw: httpx.Response(403, request=httpx.Request("POST", url)),
    )
    assert notify.push_digest(["x"]) is False


def test_a_noise_reject_cannot_orphan_a_duplicate_in_the_same_batch(kb):
    """THE VERIFIER'S REPRODUCTION, pinned. Selection computes cluster canonicals
    up front; within one batch a reject_noise row can archive the canonical
    BEFORE the reject_duplicate row flips. Without an apply-time liveness
    re-check, A retires as a duplicate whose derived_from points at an ARCHIVED
    item — a dangling canonical no automated step ever revisits."""
    from kbcore import review_apply

    b_item, b_qid = _unverified("canonical-b")
    a_item, a_qid = _unverified("duplicate-a")
    # B is noise-rejected; A is a duplicate whose canonical is B. B's lower qid
    # orders it first in the batch, archiving the canonical before A applies.
    _triage(b_qid, "reject_noise")
    _triage(a_qid, "reject_duplicate", dup_of=b_item)

    counts = review_apply.auto_apply_rejects()

    assert _status(b_item) == "archived", "the noise reject should have applied"
    assert _status(a_item) == "active", "A was retired onto a dead canonical"
    resolved, detail = _row(a_qid)
    assert not resolved, "A's row must stay open for re-selection next run"
    assert "auto_resolution" not in detail, "the claim stamp must be released"
    assert counts["applied_duplicate"] == 0
