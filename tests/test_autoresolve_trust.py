"""Evidence never retires a verified item for an unverified one (kbcore.review_trust_guard).

The evidence pass weighed only the neighbours of a pair: four extractions of one session could
supersede an older decision that a person had saved. Such a pair waits for the owner now, and
one session has one vote. Real DB (kb_test); where the guard is tested the evidence judge is a
fixed suggestion, as in the recency tests, so each "night" is one consolidate._evidence().
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from kbcore import (
    consolidation,
    db,
    evidence,
    items,
    llm,
    principals,
    review,
    review_apply,
    review_recency,
    review_restore,
    review_since,
    review_trust_guard,
    scope,
)
from kbcore.config import settings
from kbcore.consolidation import record_contradiction
from kbcore.ingest import ingest
from kbcore.items import get_item
from kbcore.supersede import supersede
from kbworker import consolidate, digest, evidence_step
from kbworker.digest_recency_lines import auto_resolve_held_line

pytestmark = pytest.mark.usefixtures("kb", "each_pass_a_night")

T0 = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
ZERO = {"auto_resolve_verified_held": 0, "auto_resolve_verified_held_open": 0}


def _pair(tag: str, old_trust: str, new_trust: str, days: float = 5) -> tuple[int, int, int]:
    """``(old, new, queue_id)``: a contradiction pair, ``new`` created ``days`` later."""
    old = ingest("acme", "decision", f"old {tag}", f"use mode 0, {tag}", uri=f"o{tag}",
                 trust=old_trust)  # fmt: skip
    new = ingest("acme", "note", f"new {tag}", f"use mode 1, {tag}", uri=f"n{tag}",
                 trust=new_trust)  # fmt: skip
    with db.transaction() as conn:
        for item, at in ((old, T0), (new, T0 + timedelta(days=days))):
            conn.execute("UPDATE items SET created_at = %s WHERE id = %s", (at, item))
    assert record_contradiction(old, new) is True
    with db.connect() as conn:
        qid = conn.execute(
            "SELECT id FROM review_queue WHERE (detail->>'a_id')::bigint = %s", (old,)
        ).fetchone()[0]
    return old, new, qid


@pytest.fixture()
def night(monkeypatch):
    """``night()`` is one evidence pass that suggests, for every open row, to keep its newer
    item; ``night.judged`` lists the pairs it asked about."""
    judged: list[tuple[int, int]] = []

    def gather(a: int, b: int) -> dict:
        judged.append((a, b))
        sugg = {"action": "supersede", "keep": b, "retire": a, "rule": "evidence: test"}
        return {"a_id": a, "b_id": b, "suggested_resolution": sugg}

    monkeypatch.setattr(evidence, "gather_evidence", gather)
    monkeypatch.setattr(consolidate, "EVIDENCE_PAIR_CAP", 10)

    def run() -> tuple[int, int, int]:
        return consolidate._evidence()

    run.judged = judged  # type: ignore[attr-defined]
    return run


def _status(item: int) -> str:
    with db.connect() as conn:
        return conn.execute("SELECT status FROM items WHERE id = %s", (item,)).fetchone()[0]


def _row(qid: int) -> tuple[bool, dict]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT resolved, detail FROM review_queue WHERE id = %s", (qid,)
        ).fetchone()


# --- the guard ------------------------------------------------------------------------


def test_a_verified_item_is_held_and_not_judged_again(night, monkeypatch):
    monkeypatch.setattr(settings, "kb_auto_resolve_judge_gate", True)

    def no_judge(*_a, **_k):
        raise AssertionError("the guard needs no judge")

    monkeypatch.setattr(llm, "items_contradict", no_judge)
    old, new, qid = _pair("a", "verified", "unverified")
    assert night() == (1, 0, 0)  # night 1: a suggestion, streak 1
    assert night() == (1, 0, 0), "a stable suggestion that must not be carried out"
    assert _status(old) == "active", "machine text retired what a person had saved"
    resolved, detail = _row(qid)
    hold = detail["auto_resolve_hold"]
    assert resolved is False
    assert (hold["kind"], hold["keep"], hold["retire"]) == ("verified_retire", new, old)
    assert hold["reason"].isascii() and hold["reason"] == (
        "held: would retire a verified item for an unverified one - owner decision"
    )
    assert detail["suggested_resolution"]["retire"] == old, "the suggestion stays visible"
    held = {**ZERO, "auto_resolve_verified_held": 1, "auto_resolve_verified_held_open": 1}
    assert evidence_step._TRUST_STATS == held
    assert evidence_step._EVIDENCE_STATS == {"auto_resolve_held": 0, "auto_resolve_held_open": 0}

    asked = len(night.judged)
    assert night() == (0, 0, 0) and len(night.judged) == asked, "held means not asked again"
    assert _row(qid) == (False, detail), "and nothing on the row is rewritten"
    assert evidence_step._TRUST_STATS == {**ZERO, "auto_resolve_verified_held_open": 1}

    # retiring the verified one when it is also the newer one is the recency guard's case
    old, new, qid = _pair("a2", "unverified", "verified")
    out = review_recency.resolve_contradiction(qid, old, new)
    assert out == review_recency.Outcome(None, "newer_retire")


@pytest.mark.parametrize(
    ("old_trust", "new_trust"),
    [("verified", "verified"), ("unverified", "unverified"), ("unverified", "verified")],
)
def test_every_other_pair_still_resolves(night, old_trust, new_trust):
    old, new, qid = _pair("b", old_trust, new_trust)
    night()
    assert night() == (1, 1, 0)
    assert _status(old) == "superseded" and _row(qid)[0] is True
    assert review_since.resolved_pairs(None) == [[new, old]]
    assert evidence_step._TRUST_STATS == ZERO


def test_the_hold_is_the_owners_to_lift(night):
    from kbcli.main import app

    old, new, qid = _pair("c", "verified", "unverified")
    night()
    night()
    out = CliRunner().invoke(app, ["review", "apply", "--all"]).output
    assert f"[{qid}] skipped: held: would retire a verified item" in out
    assert _status(old) == "active"
    assert review.apply_suggestion(qid) == old, "the owner may decide so"
    assert _status(old) == "superseded" and _row(qid)[0] is True


def test_only_the_owner_is_told_why_a_pair_waits(night):
    """The reason can name an item, and a reviewer's view of the row is an allowlist."""
    _pair("r", "verified", "unverified")
    night()
    night()
    assert [e.waits for e in review.list_open_review()] == [review_trust_guard.HOLD_REASON]
    principals.create_principal("reviewer", kind="token", role="reviewer")
    principals.grant("reviewer", "acme", rw=True)
    with scope.use_principal(principals.resolve_name("reviewer")):
        assert [e.waits for e in review.list_open_review()] == [None]


def test_a_hold_ends_when_the_owner_confirms_the_item_to_keep(night):
    """Its reason is gone then: a verified item may lose to another verified one."""
    old, new, qid = _pair("d", "verified", "unverified")
    other, _new, other_qid = _pair("d2", "verified", "unverified")
    night()
    assert night() == (2, 0, 0)
    review.promote(review.queue_review(new, "unverified_extraction", {}))
    assert night() == (1, 1, 0), "looked at again, and only this one"
    assert _status(old) == "superseded" and _row(qid)[0] is True
    assert evidence_step._TRUST_STATS == {**ZERO, "auto_resolve_verified_held_open": 1}
    assert _status(other) == "active" and "auto_resolve_hold" in _row(other_qid)[1]


def test_an_item_confirmed_while_the_judge_reads_the_pair_is_kept(night, monkeypatch):
    """The judge takes seconds to minutes, and the owner promotes the older item meanwhile."""
    monkeypatch.setattr(settings, "kb_auto_resolve_judge_gate", True)
    old, _new, qid = _pair("e", "unverified", "unverified")
    extraction = review.queue_review(old, "unverified_extraction", {})

    def reads_the_pair(*_a, **_k):
        review.promote(extraction)
        return True

    monkeypatch.setattr(llm, "items_contradict", reads_the_pair)
    night()
    assert night() == (1, 0, 0)
    assert _status(old) == "active", "what the owner confirmed seconds ago was retired"
    assert _row(qid)[1]["auto_resolve_hold"]["kind"] == "verified_retire"
    assert evidence_step._TRUST_STATS["auto_resolve_verified_held"] == 1


@pytest.mark.parametrize("how", ["restore", "archive --undo", "undo-auto"])
def test_what_the_owner_brought_back_waits_for_them_in_every_pair(night, how):
    """Their veto was only on the pair that had taken the note out. In another one, or beside the
    note that took the place of the other, it was gone again two nights later."""
    old, _new, qid = _pair("back", "unverified", "verified")
    third = ingest("acme", "note", "third", "use mode 2", uri="z", trust="unverified")
    if how == "restore":
        supersede(old, new_item_id=third, reason=review_recency.AUTO_RESOLVE_REASON)
        review_restore.restore_auto_resolved(old, apply=True)
    elif how == "archive --undo":
        items.archive_item(old)
        items.unarchive_item(old)
    else:
        own = review.queue_review(old, "unverified_extraction", {})
        said = {"action": "reject_noise", "reason": "r", "at": T0.isoformat()}
        evidence.update_review_detail(own, {"triage": said, "auto_resolution": None})
        evidence.update_review_detail(qid, {"suggested_resolution": None})
        with db.transaction() as conn:
            conn.execute("UPDATE review_queue SET resolved = true WHERE id = %s", (qid,))
        assert review_apply.auto_apply_rejects()["applied_noise"] == 1
        review_apply.undo_auto_applied(datetime.now(UTC) - timedelta(minutes=5))
        review.dismiss(own)  # the last word on that row is another one now
        with db.transaction() as conn:
            conn.execute("UPDATE review_queue SET resolved = false WHERE id = %s", (qid,))
    assert _status(old) == "active"
    for _ in range(4):  # the other one is verified, so nothing else holds the pair
        night()
    assert _status(old) == "active" and _row(qid)[0] is False
    hold = _row(qid)[1]["auto_resolve_hold"]
    assert hold["reason"] == review_trust_guard.HOLD_BACK and hold["reason"].isascii()
    corrected = get_item(supersede(old, new_body="use mode 3", reason="read again"))
    assert not {"restored", "unarchived"} & corrected.meta.keys(), "another text, never gone"


@pytest.mark.parametrize(
    ("old_trust", "retire", "why"),
    [
        ("verified", "old", "held: would retire a verified item for an unverified one"),
        ("unverified", "new", "held: would retire the newer item (+5.0 d)"),
    ],
)
def test_apply_all_leaves_out_what_the_next_night_would_hold(old_trust, retire, why):
    """The hold is stamped on the second night. A bulk run after the first one retired the
    item without a word."""
    from kbcli.main import app

    old, new, qid = _pair("p", old_trust, "unverified")
    lose, keep = (old, new) if retire == "old" else (new, old)
    sugg = {"action": "supersede", "keep": keep, "retire": lose, "rule": "evidence: test"}
    evidence.update_review_detail(qid, {"suggested_resolution": sugg, "suggestion_streak": 1})
    out = CliRunner().invoke(app, ["review", "apply", "--all"]).output
    assert f"[{qid}] skipped: {why}" in out and "1 held row(s) skipped (--include-held)" in out
    assert _status(lose) == "active" and _row(qid)[0] is False
    CliRunner().invoke(app, ["review", "apply", "--all", "--include-held"])
    assert _status(lose) == "superseded"


def test_a_hold_that_became_moot_is_taken_out_of_the_count(night):
    """``y`` loses to the unverified ``x`` (held), then a later row retires ``x``."""
    y, x, held = _pair("f", "verified", "unverified")
    z = ingest("acme", "note", "third", "use mode 2", uri="z", trust="unverified")
    with db.transaction() as conn:
        conn.execute("UPDATE items SET created_at = %s WHERE id = %s", (T0 + timedelta(9), z))
    assert record_contradiction(x, z)
    night()
    assert night() == (2, 1, 1)
    assert (_status(y), _status(x)) == ("active", "superseded") and _row(held)[0] is True
    assert evidence_step._TRUST_STATS == ZERO
    assert review_since.resolved_pairs(None) == [[z, x]]


def test_the_review_page_says_that_a_pair_waits_for_the_owner(night, monkeypatch):
    """It promised a resolution "after 2 stable nights" that never came."""
    from kbweb.server import build_app

    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    client = TestClient(build_app(), base_url="https://testserver")
    client.post("/login", data={"token": settings.kb_token})

    def page(show: str = "?show=contradiction") -> str:
        return " ".join(client.get(f"/review{show}").text.split())

    _old, _new, qid = _pair("web", "verified", "unverified")
    night()
    promise = "auto-resolves after 2 stable nights unless a guard holds it for the owner"
    assert promise in page() and "held: would retire" not in page()
    assert "Nothing open here" in page(""), "the list starts with what waits for the owner"
    night()
    assert "held: would retire a verified item for an unverified one - owner decision" in page()
    assert "auto-resolves after" not in page() and f"kb review apply {qid}" in page()
    assert "held: would retire a verified item" in page("")


# --- the digest -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("counts", "line"),
    [
        (
            {"auto_resolve_verified_held_open": 3},
            "auto-resolve held: 3 (would retire a verified or restored item)",
        ),
        (
            {"auto_resolve_verified_held_open": 3, "auto_resolve_verified_held": 1},
            "auto-resolve held: 3 (+1 tonight; would retire a verified or restored item)",
        ),
        (
            {
                "auto_resolve_held_open": 31,
                "auto_resolve_held": 2,
                "auto_resolve_verified_held_open": 3,
                "auto_resolve_verified_held": 1,
            },
            "auto-resolve held: 34 (+3 tonight; 31 would retire the newer item, "
            "3 a verified or restored one)",
        ),
        ({"auto_resolved_pairs": [[101, 99]]}, "auto-resolved: 1 (kept 101 over 99)"),
        (
            {"auto_resolved_pairs": [[101, 99], [205, 203]], "auto_resolve_held_open": 4},
            "auto-resolved: 2 (kept 101 over 99, 205 over 203); "
            "auto-resolve held: 4 (would retire the newer item)",
        ),
        (
            {"auto_resolved_pairs": [[n, n - 1] for n in range(10, 80, 10)]},
            "auto-resolved: 7 (kept 10 over 9, 20 over 19, 30 over 29, 40 over 39, 50 over 49, "
            "+2 more)",
        ),
    ],
)
def test_the_digest_counts_holds_and_names_what_was_resolved(counts, line):
    assert auto_resolve_held_line(counts) == line and line.isascii()
    assert digest.digest_lines(counts) == [line], "one line, whatever happened"
    assert auto_resolve_held_line(ZERO) is None and digest.digest_lines(ZERO) == []


@pytest.fixture()
def whole_pass(night, monkeypatch):
    """``consolidate.main`` with the evidence judge of ``night`` and no other model."""
    monkeypatch.setattr(llm, "items_contradict", lambda *a: False)
    monkeypatch.setattr(llm, "summarize_items", lambda *a: "")
    return consolidate.main


def test_the_nightly_report_and_push_carry_both(whole_pass):
    held_old, _new, _q = _pair("g", "verified", "unverified")
    lost, won, _q2 = _pair("h", "unverified", "unverified")
    whole_pass()
    counts = whole_pass()
    assert counts["auto_resolved_pairs"] == [[won, lost]] and _status(held_old) == "active"
    assert (
        f"auto-resolved: 1 (kept {won} over {lost}); "
        "auto-resolve held: 1 (+1 tonight; would retire a verified or restored item)"
    ) in digest.digest_lines(counts)
    report = get_item(counts["report_item_id"])
    assert report.meta["auto_resolved_pairs"] == [[won, lost]]
    assert "auto_resolved_pairs" not in report.body, "a list of ids is no search vocabulary"
    assert whole_pass()["auto_resolved_pairs"] == [], "named once"


def test_a_pass_cut_before_its_push_leaves_the_pairs_to_the_next_one(whole_pass, monkeypatch):
    """The push is the last thing a pass does, hours after the evidence step at the weekend."""
    lost, won, _q = _pair("cut", "unverified", "unverified")
    whole_pass()

    def power_cut(*_a, **_k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(consolidation, "archive_stale", power_cut)  # the step after the evidence
        with pytest.raises(KeyboardInterrupt):
            whole_pass()
    assert _status(lost) == "superseded"
    counts = whole_pass()  # the catch-up after boot
    assert counts["auto_resolved_pairs"] == [[won, lost]]
    assert f"auto-resolved: 1 (kept {won} over {lost})" in digest.digest_lines(counts)


def test_a_pair_that_the_owner_took_back_is_not_named(night):
    old, new, qid = _pair("back", "unverified", "unverified")
    night()
    night()
    assert review_since.resolved_pairs(None) == [[new, old]]
    assert review_since.resolved_pairs(datetime.now(UTC)) == [], "only what is new"
    review_restore.restore_auto_resolved(old, apply=True)
    assert review_since.resolved_pairs(None) == []
    review.resolve_via_supersede(qid, new)  # settled by hand: the evidence did not do it
    assert _row(qid)[0] is True and review_since.resolved_pairs(None) == []


# --- one session, one vote ----------------------------------------------------------------


def _vec(*head: float) -> str:
    v = [float(x) for x in head] + [0.0] * (settings.kb_embed_dim - len(head))
    return "[" + ",".join(repr(x) for x in v) + "]"


def _near(anchor: str, n: int) -> str:
    """A vector close to side a (1, 0) or side b (0, 1), the closer the smaller ``n``."""
    tilt = 0.05 + n * 0.01
    return _vec(1.0, tilt) if anchor == "a" else _vec(tilt, 1.0)


def _supporter(side: str, n: int, *, kind: str = "session", uri: str, trust: str = "unverified"):
    item = ingest(
        "globex",
        "note",
        f"{side} says so {uri} {n}",
        f"side {side} is right, {uri} {n}",
        kind=kind,
        uri=uri,
        trust=trust,
    )
    with db.transaction() as conn:
        conn.execute(
            "UPDATE chunks SET embedding = %s::vector WHERE item_id = %s", (_near(side, n), item)
        )
    return item


@pytest.fixture()
def sides(monkeypatch):
    """``(a, b)``: a pair with embeddings far apart; the judge reads the side off the title."""
    a = ingest("acme", "decision", "mode 0", "use mode 0", uri="a")
    b = ingest("acme", "note", "mode 1", "use mode 1", uri="b", trust="unverified")
    with db.transaction() as conn:
        for item, vec in ((a, _vec(1.0)), (b, _vec(0.0, 1.0))):
            conn.execute("UPDATE chunks SET embedding = %s::vector WHERE item_id = %s", (vec, item))
    monkeypatch.setattr(llm, "evidence_side", lambda *t: t[4][0] if t[4][0] in "ab" else "neither")
    return a, b


@pytest.mark.parametrize(
    "uris",
    [
        ["session:0b1c"] * 4,
        [f"/home/u/.claude/projects/x/s.jsonl:{n}00-{n + 1}00" for n in range(4)],
        [f"/home/u/.claude/projects/x/s.jsonl:0-900#p{n}" for n in range(4)],
    ],
)
def test_a_session_counts_once_as_a_supporter(sides, uris):
    """Four extractions of one session outvoted a decision (4 supporters, weight 4)."""
    a, b = sides
    for n, uri in enumerate(uris):
        _supporter("b", n, uri=uri)
    found = evidence.gather_evidence(a, b)
    assert (found["in_favor_b"], found["weighted_b"]) == (1, 1)
    assert found["suggested_resolution"] is None
    assert [e["side"] for e in found["evidence"]] == ["b"] * 4, "each stays on record"


@pytest.mark.parametrize(
    "address", ["session:2026122{n}-1015", "chat:{n}-7", "doc://acme/m:2026-{n}"]
)
def test_an_address_that_ends_in_numbers_is_a_session_of_its_own(sides, address):
    """Only the local flush writes a byte range behind a path; a client may name its sessions by
    date, and four of them are four witnesses."""
    a, b = sides
    for n in range(4):
        _supporter("b", n, uri=address.format(n=n))
    assert evidence.gather_evidence(a, b)["in_favor_b"] == 4


def test_independent_sources_still_add_up(sides):
    a, b = sides
    for n, session in enumerate([0, 1, 2, 3, 3]):
        _supporter("b", n, uri=f"session:{session}")
    found = evidence.gather_evidence(a, b)
    assert (found["in_favor_b"], found["weighted_b"]) == (4, 4)
    assert found["suggested_resolution"]["keep"] == b
    # items without a session are sources of their own, whatever they share
    for n in range(2):
        _supporter("a", n, kind="chat", uri="ticket 7", trust="verified")
    found = evidence.gather_evidence(a, b)
    assert (found["in_favor_a"], found["weighted_a"]) == (2, 4)


@pytest.mark.parametrize("trusts", [("verified", "unverified"), ("unverified", "verified")])
def test_a_session_votes_with_its_best_trust_and_on_both_sides(sides, trusts):
    a, b = sides
    for n, trust in enumerate(trusts):
        _supporter("b", n, uri="session:x", trust=trust)
    _supporter("a", 0, uri="session:x")
    found = evidence.gather_evidence(a, b)
    assert (found["in_favor_a"], found["weighted_a"]) == (1, 1)
    assert (found["in_favor_b"], found["weighted_b"]) == (1, 2)


def test_a_sessions_missing_verdicts_weigh_once(sides, monkeypatch):
    """Three cut replies about one session could have been one vote for the other side."""
    a, b = sides
    for n in range(4):
        _supporter("b", n, uri=f"session:{n}")
    for n in range(3):
        _supporter("a", n, uri="session:cut")
    monkeypatch.setattr(llm, "evidence_side", lambda *t: "b" if t[4][0] == "b" else None)
    found = evidence.gather_evidence(a, b)
    assert found["no_verdict"] == 3 and found["suggested_resolution"]["keep"] == b  # 4 >= 3 x 1


def test_both_sides_name_candidates_in_turn(sides):
    """Eight near-copies of b took all eight slots; a's supporters were never asked."""
    a, b = sides
    copies = [_supporter("b", n, uri=f"session:b{n}") for n in range(9)]
    backers = [_supporter("a", n + 9, uri=f"session:a{n}") for n in range(3)]
    asked = [e["item_id"] for e in evidence.gather_evidence(a, b)["evidence"]]
    assert len(asked) == evidence.MAX_CANDIDATES
    in_turn = [item for pair in zip(backers, copies, strict=False) for item in pair]
    assert asked[:6] == in_turn, "nearest first on either side"


@pytest.mark.parametrize("windows", [4, 30])
@pytest.mark.parametrize("side", ["a", "b"])
def test_the_repeats_of_a_session_take_no_slot_from_other_witnesses(sides, side, windows):
    """A session restates its own decision in many windows, nearer than the three documents that
    agree with it. The windows took all of that side's slots and were one vote, so the four
    sessions on the other side won 4 to 1 and the documents were never asked."""
    a, b = sides
    other = "b" if side == "a" else "a"
    for n in range(windows):
        _supporter(side, n, uri="session:long")
    for n in range(3):
        _supporter(side, windows + n, kind="git", uri=f"doc{n}.md", trust="verified")
    for n in range(4):
        _supporter(other, n, uri=f"session:{n}")
    found = evidence.gather_evidence(a, b)
    assert (found[f"in_favor_{side}"], found[f"weighted_{side}"]) == (4, 7)
    assert (found[f"in_favor_{other}"], found[f"weighted_{other}"]) == (4, 4)
    assert found["suggested_resolution"] is None
    assert len(found["evidence"]) == evidence.MAX_CANDIDATES, "no more judge calls than before"


def test_the_repeats_of_a_session_are_asked_when_slots_are_left(sides, monkeypatch):
    """The nearest item of a session may say nothing about the pair while another one does."""
    a, b = sides
    items = [_supporter("b", n, uri="session:x") for n in range(4)]
    says_b = get_item(items[1]).title  # the nearest one of neither side
    monkeypatch.setattr(llm, "evidence_side", lambda *t: "b" if t[4] == says_b else "neither")
    found = evidence.gather_evidence(a, b)
    assert sorted(e["item_id"] for e in found["evidence"]) == items
    assert found["in_favor_b"] == 1
