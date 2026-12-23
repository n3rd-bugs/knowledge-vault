"""KB 68379 — triage asks the next seed, then RESTS a row whose attempt stored nothing.

Review row 55403's gemma4 reply thought to the 16k window at its production seed in every
top-up slice and on every night (16 times, ~144 s each); probed at seeds +1, +2 and +3 it
answered in 16-28 s. These pin the three parts of the fix:

* the judge (llm.triage_extraction): the production request is byte-identical, a draw with
  no usable verdict is asked once more at the next seed, and a re-admitted row gets FRESH
  draws (seed +2k, +2k+1);
* the rest (kbcore.triage_rest): an attempt that stores nothing stamps the OPEN, untriaged
  row; pending_triage skips it for a week under the same generation scope, then offers it
  after every fresh row; malformed stamps never raise and never empty the selection;
* the breaker: fresh rows that stop yielding verdicts stand triage down for the run.

Real DB (kb_test) for the queue; the model is always mocked.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from kbcore import db, llm, review, review_list, review_triage, triage_rest
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable, ExtractionFailed, ExtractorUnavailable
from kbcore.ingest import ingest
from kbcore.models import ReviewEntry
from kbcore.render import render_review
from kbcore.review import queue_review

KEEP = '{"action": "keep", "dup_of": null, "rationale": "durable"}'
ITEM = {"id": 1, "project": "p", "type": "note", "title": "t", "body": "b", "tags": []}
SIMILAR = [{"id": 7, "title": "existing", "similarity": 0.9, "status": "active"}]


def _seed() -> int:
    return llm._draw_seed("t", "b", "7")


@pytest.fixture()
def chat(monkeypatch):
    """llm._chat scripted per call; records (messages, kwargs)."""
    state: dict = {"replies": [], "calls": []}

    def fake(messages, **kw):
        state["calls"].append((messages, kw))
        return state["replies"].pop(0)

    monkeypatch.setattr(llm, "_chat", fake)
    return state


# --- the judge ----------------------------------------------------------------------


# The triage prompt as it stood in llm.py before it moved to llm_prompts (KB 68379), verbatim.
TRIAGE_SYSTEM_7073E60 = (
    "You triage ONE machine-extracted knowledge item that awaits human review. "
    "Answer STRICT JSON only, shaped exactly like:\n"
    '{"action": "keep", "dup_of": null, "rationale": "<one sentence>"}\n'
    "Rules:\n"
    '- action is one of: "keep", "reject_noise", "reject_duplicate".\n'
    "- keep: durable, self-contained engineering knowledge (a decision, gotcha, "
    "bug/fix pair, config, reusable snippet).\n"
    "- reject_noise: chit-chat, transient status, tool output, or content that is "
    "meaningless outside its original session.\n"
    "- reject_duplicate: the SAME knowledge already exists in one of the listed "
    "similar items; set dup_of to that item's integer id. dup_of MUST be one of "
    "the listed ids — if none matches, use keep.\n"
    "- If unsure, answer keep. rationale is one short sentence."
)


def test_the_production_request_is_unchanged_and_a_verdict_costs_one_call(chat):
    chat["replies"] = [KEEP]
    assert llm.triage_extraction(ITEM, SIMILAR, 0) == {
        "action": "keep",
        "dup_of": None,
        "rationale": "durable",
    }
    [(messages, kw)] = chat["calls"]
    # literals, not values computed through llm: a drifted prompt or seed must fail here
    assert kw == {"json_format": True, "seed": 493711244}
    assert messages == [
        {"role": "system", "content": TRIAGE_SYSTEM_7073E60},
        {
            "role": "user",
            "content": "Item under review:\ntype: note\nproject: p\ntitle: t\ntags: -\n"
            "body:\nb\n\nTimes this item was recalled by a user: 0\n\n"
            "Similar existing items:\n- id 7: existing (similarity 0.900, status active)\n\n"
            "Answer with the JSON verdict.",
        },
    ]


def test_a_draw_with_no_verdict_is_asked_once_more_at_the_next_seed(chat):
    chat["replies"] = ["", KEEP]  # '' is what a window cut mid-think reads as
    out = llm.triage_extraction(ITEM, SIMILAR, 0)
    assert out["action"] == "keep" and out["draw"] == 1  # audit: not the production seed
    first, second = chat["calls"]
    assert [first[1]["seed"], second[1]["seed"]] == [_seed(), _seed() + 1]
    assert first[0] == second[0]  # same messages: only the draw moves


def test_a_readmitted_row_gets_two_fresh_draws(chat):
    chat["replies"] = ["", KEEP]
    out = llm.triage_extraction(ITEM, SIMILAR, 0, attempt=2)
    assert [c[1]["seed"] for c in chat["calls"]] == [_seed() + 4, _seed() + 5]
    assert out["draw"] == 5


@pytest.mark.parametrize(
    ("replies", "outcome"),
    [
        (["", "not json"], ExtractionFailed),  # no draw parsed: content, never an outage
        (["", '{"action": "obliterate"}'], None),  # one parsed, refused by validation
        (['{"action": "reject_duplicate", "dup_of": 99}', ""], None),  # hallucinated dup id
        (['{"action": "obliterate"}', '{"action": "purge"}'], None),
    ],
)
def test_two_unusable_draws(chat, replies, outcome):
    chat["replies"] = list(replies)
    if outcome is ExtractionFailed:
        with pytest.raises(ExtractionFailed, match="triage returned unparseable output"):
            llm.triage_extraction(ITEM, SIMILAR, 0)
    else:
        assert llm.triage_extraction(ITEM, SIMILAR, 0) is None
    assert len(chat["calls"]) == 2


def test_an_outage_on_the_second_draw_still_propagates(monkeypatch):
    replies = iter([""])

    def fake(messages, **kw):
        try:
            return next(replies)
        except StopIteration:
            raise ExtractorUnavailable("ollama down") from None

    monkeypatch.setattr(llm, "_chat", fake)
    with pytest.raises(ExtractorUnavailable):
        llm.triage_extraction(ITEM, SIMILAR, 0)


# --- the rest -----------------------------------------------------------------------


def _row(tag: str) -> tuple[int, int]:
    item = ingest("p", "note", f"note {tag}", f"body {tag}", trust="unverified", uri=tag)
    return item, queue_review(item, "unverified_extraction", {"rejected_count": 0})


def _detail(qid: int) -> dict:
    with db.connect() as conn:
        return conn.execute("SELECT detail FROM review_queue WHERE id = %s", (qid,)).fetchone()[0]


def _set_stamp(qid: int, stamp) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET detail = COALESCE(detail, '{}'::jsonb) "
            "|| jsonb_build_object('triage_failed', %s::jsonb) WHERE id = %s",
            (json.dumps(stamp), qid),
        )


def _stamp(*, days_ago: float = 0.0, count: int = 1, scope: str | None = None) -> dict:
    at = datetime.now(UTC) - timedelta(days=days_ago)
    return {
        "at": at.isoformat(),
        "at_epoch": at.timestamp(),
        "model": settings.kb_extract_model,
        "scope": scope or triage_rest.scope(),
        "count": count,
    }


def _pending() -> list[int]:
    return [r["queue_id"] for r in review_triage.pending_triage(50)]


def _fake_triage(monkeypatch, outcome_for):
    calls: list[tuple[int, int]] = []

    def fake(item, similar, usage_count, attempt=0):
        calls.append((item["id"], attempt))
        out = outcome_for(item["id"])
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(llm, "triage_extraction", fake)
    return calls


def test_an_attempt_that_stores_nothing_rests_the_row_for_a_week(kb, monkeypatch):
    (bad, qbad), (good, _qgood) = _row("bad"), _row("good")
    keep = {"action": "keep", "dup_of": None, "rationale": "r"}
    calls = _fake_triage(monkeypatch, lambda i: ExtractionFailed("x") if i == bad else keep)
    assert review_triage.run_triage(50) == 1
    stamp = _detail(qbad)["triage_failed"]
    assert stamp["count"] == 1 and stamp["model"] == settings.kb_extract_model
    assert stamp["scope"] == triage_rest.scope() and stamp["at_epoch"] > 0
    assert "triage" not in _detail(qbad)  # still untriaged: never a verdict, never expirable
    assert _pending() == []  # good got its verdict, bad rests
    assert review_triage.run_triage(50) == 0  # the next slice does not pay for it again
    assert calls == [(bad, 0), (good, 0)]
    assert triage_rest.take_counts() == {"rested": 1}


def test_an_invalid_verdict_rests_the_row_too(kb, monkeypatch):
    _item, q = _row("invalid")
    _fake_triage(monkeypatch, lambda i: None)
    assert review_triage.run_triage(50) == 0
    assert _detail(q)["triage_failed"]["count"] == 1


def test_after_the_rest_the_row_comes_back_last_with_fresh_draws(kb, monkeypatch):
    (old, qold), (new, qnew) = _row("old"), _row("new")
    _set_stamp(qold, _stamp(days_ago=7))  # a week ago: due again
    rows = review_triage.pending_triage(50)
    assert [r["queue_id"] for r in rows] == [qnew, qold]  # retries after every fresh row
    assert [r["attempt"] for r in rows] == [0, 1]
    calls = _fake_triage(monkeypatch, lambda i: None)
    review_triage.run_triage(50)
    assert calls == [(new, 0), (old, 1)]  # the judge moves the retry's draws forward
    assert _detail(qold)["triage_failed"]["count"] == 2  # counted on, not reset


@pytest.mark.parametrize(
    "stamp",
    [
        _stamp(days_ago=7),  # the rest is over
        _stamp(scope="another-model:12b|ctx=16384|np=16384"),  # another model may answer
        _stamp(days_ago=-0.5),  # dated 12 h ahead: a clock fault never parks a row
    ],
)
def test_only_a_recent_stamp_of_this_scope_rests(kb, stamp):
    _item, q = _row("scoped")
    _set_stamp(q, stamp)
    assert _pending() == [q]


def test_the_scope_follows_the_model_window_and_cap(kb, monkeypatch):
    _item, q = _row("scope")
    _set_stamp(q, _stamp())
    assert _pending() == []
    monkeypatch.setattr(settings, "kb_llm_num_predict", 4096)  # a lowered cap was the fault
    assert _pending() == [q]
    assert review_triage.pending_triage(50)[0]["attempt"] == 0  # draws restart in a new scope


def _ours(**fields) -> dict:
    """A stamp of the CURRENT scope (so the CASE reaches its casts), at the epoch's dawn."""
    return {"scope": triage_rest.scope(), "at_epoch": 1.0, **fields}


@pytest.mark.parametrize(
    ("make", "attempt"),
    [
        (lambda: "garbage", 0),
        (lambda: [1, 2], 0),
        (lambda: 5, 0),
        (lambda: {"at_epoch": None, "scope": None, "model": None}, 0),
        (lambda: _ours(at_epoch="yesterday"), 0),  # not a number: never cast, never rests
        (lambda: _ours(at_epoch={"x": 1}), 0),
        (lambda: _ours(count="many"), 0),
        (lambda: _ours(count=[3]), 0),
        (lambda: _ours(count=1e30), triage_rest.MAX_ATTEMPT),  # cast, then clamped
        (lambda: _ours(count=-5), 0),
        (lambda: _ours(count=2.7), 2),
    ],
)
def test_a_malformed_stamp_never_raises_and_never_rests(kb, make, attempt):
    _item, q = _row("malformed")
    _set_stamp(q, make())
    rows = review_triage.pending_triage(50)
    assert [r["queue_id"] for r in rows] == [q]
    assert rows[0]["attempt"] == attempt


def test_a_verdict_moves_the_failure_stamp_aside(kb):
    (_a, q), (_b, plain) = _row("recovered"), _row("plain")
    _set_stamp(q, _stamp(days_ago=8, count=1))
    assert review_triage.store_triage(q, {"action": "keep", "dup_of": None, "draw": 2})
    detail = _detail(q)
    assert "triage_failed" not in detail  # a later re-queue must not read as resting
    assert detail["triage_failed_prior"]["count"] == 1  # kept for audit (Invariant 5)
    assert detail["triage"]["draw"] == 2 and detail["rejected_count"] == 0
    assert review_triage.store_triage(plain, {"action": "keep", "dup_of": None})
    assert "triage_failed_prior" not in _detail(plain)  # no stamp, no key


def test_rows_without_a_stamp_or_with_an_odd_detail_are_still_selected(kb):
    (_a, qa), (_b, qb), (_c, qc) = _row("plain"), _row("empty"), _row("array")
    with db.transaction() as conn:
        conn.execute("UPDATE review_queue SET detail = '{}'::jsonb WHERE id = %s", (qb,))
        conn.execute("UPDATE review_queue SET detail = '[1]'::jsonb WHERE id = %s", (qc,))
    assert _pending() == [qa, qb, qc]  # a NULL inside NOT must never empty the selection


def test_a_resolved_or_triaged_row_is_never_stamped(kb):
    (_a, qa), (_b, qb) = _row("resolved"), _row("triaged")
    review.dismiss(qa)
    assert review_triage.store_triage(qb, {"action": "keep", "dup_of": None, "rationale": "r"})
    assert triage_rest.rest_failed_triage(qa) is False
    assert triage_rest.rest_failed_triage(qb) is False
    assert "triage_failed" not in _detail(qa) and "triage_failed" not in _detail(qb)
    assert triage_rest.take_counts() == {}


@pytest.mark.parametrize(
    "fault",
    [
        ExtractorUnavailable("ollama down"),
        EmbedderUnavailable("embedder down"),
        RuntimeError("a bug, not a verdict"),
    ],
)
def test_outages_and_bugs_never_stamp(kb, monkeypatch, fault):
    _item, q = _row("fault")
    if isinstance(fault, EmbedderUnavailable):

        def similar(*_a, **_k):
            raise fault

        monkeypatch.setattr(review_triage.graph, "similar", similar)
    else:
        _fake_triage(monkeypatch, lambda i: fault)
    review_triage.run_triage(50)
    assert "triage_failed" not in (_detail(q) or {})
    assert _pending() == [q]


def test_a_stand_down_never_stamps(kb, monkeypatch):
    _item, q = _row("stopped")
    _fake_triage(monkeypatch, lambda i: None)
    assert review_triage.run_triage(50, should_stop=lambda: "deadline") == 0
    assert "triage_failed" not in _detail(q)


def test_a_resting_row_stays_in_the_backlog_gauge_and_never_quiet_expires(kb, monkeypatch):
    from kbcore import review_auto, review_expire

    _item, q = _row("gauge")
    aged = "UPDATE review_queue SET created_at = now() - interval '90 days' WHERE id = %s"
    with db.transaction() as conn:  # old enough for quiet expiry, never recalled
        conn.execute(aged, (q,))
    _fake_triage(monkeypatch, lambda i: None)
    review_triage.run_triage(50)
    assert review_auto.curation_counts(30)["never_triaged_open"] == 1
    assert review_expire.expire_quiet_rows(30, cap=0)["expired"] == 0  # still needs a verdict


def test_the_owner_sees_why_a_row_waits_and_a_grantee_does_not(kb):
    def line(stamp: dict) -> str:
        detail = {"rejected_count": 0, "triage_failed": stamp}
        entry = ReviewEntry(queue_id=9, reason="unverified_extraction", detail=detail)
        return render_review([entry])

    text = line(_stamp(count=2))
    assert "no verdict after 2 attempt(s)" in text and settings.kb_extract_model in text
    assert "resting until" in text
    assert "due again" in line(_stamp(days_ago=8))  # the rest is over: never "resting"
    assert "asked afresh" in line(_stamp(scope="another:12b|ctx=1|np=1"))
    detail = {"rejected_count": 0, "triage_failed": _stamp()}
    assert "triage_failed" not in review_list._scrub_node(detail, set())  # the allowlist drops it


# --- the breaker --------------------------------------------------------------------


def test_fresh_rows_without_verdicts_stand_triage_down_for_the_run(kb, monkeypatch):
    rows = [_row(f"broken{i}") for i in range(6)]
    calls = _fake_triage(monkeypatch, lambda i: None)  # a broken model: nothing usable
    assert review_triage.run_triage(50) == 0
    assert len(calls) == triage_rest.BREAKER_CONSECUTIVE  # three rows, not the batch
    stamped = [q for _i, q in rows if "triage_failed" in _detail(q)]
    assert len(stamped) == triage_rest.BREAKER_CONSECUTIVE
    assert review_triage.run_triage(50) == 0  # the next slice of the same run does nothing
    assert len(calls) == triage_rest.BREAKER_CONSECUTIVE
    assert triage_rest.take_counts() == {"rested": 3, "breaker": 1}  # a run start resets it
    review_triage.run_triage(50)
    assert len(calls) == 2 * triage_rest.BREAKER_CONSECUTIVE


def test_half_of_six_fresh_rows_without_a_verdict_trips_it_too(kb, monkeypatch):
    rows = [_row(f"alternating{i}") for i in range(9)]
    keep = {"action": "keep", "dup_of": None, "rationale": "r"}
    bad = {rows[i][0] for i in (0, 2, 4, 6)}  # never two in a row: the streak rule stays quiet
    calls = _fake_triage(monkeypatch, lambda i: None if i in bad else keep)
    assert review_triage.run_triage(50) == 3
    assert len(calls) == triage_rest.BREAKER_MIN  # 3 of 6 fresh rows gave nothing: stand down
    assert triage_rest.take_counts() == {"rested": 3, "breaker": 1}


def test_a_scattered_failure_never_trips_it(kb, monkeypatch):
    rows = [_row(f"mixed{i}") for i in range(8)]
    keep = {"action": "keep", "dup_of": None, "rationale": "r"}
    bad = {rows[1][0], rows[4][0]}
    _fake_triage(monkeypatch, lambda i: None if i in bad else keep)
    assert review_triage.run_triage(50) == 6
    assert triage_rest.take_counts() == {"rested": 2}


def test_due_retries_neither_count_toward_nor_trip_the_breaker(kb, monkeypatch):
    retries = [_row(f"retry{i}") for i in range(4)]
    for _i, q in retries:
        _set_stamp(q, _stamp(days_ago=8))
    fresh = _row("fresh")
    keep = {"action": "keep", "dup_of": None, "rationale": "r"}
    calls = _fake_triage(monkeypatch, lambda i: keep if i == fresh[0] else None)
    review_triage.run_triage(50)
    assert len(calls) == 5  # four failing retries did not stand the batch down
    assert calls[0] == (fresh[0], 0)  # and they came after the fresh row
    assert triage_rest.take_counts() == {"rested": 4}


def test_a_later_draw_verdict_is_counted(kb, monkeypatch):
    _item, _q = _row("later")
    verdict = {"action": "keep", "dup_of": None, "rationale": "r", "draw": 1}
    _fake_triage(monkeypatch, lambda i: verdict)
    assert review_triage.run_triage(50) == 1
    assert triage_rest.take_counts() == {"later_draw_verdicts": 1}


def test_the_run_report_carries_the_rest_counts_in_meta_only(kb):
    from kbworker import run_report

    triage_rest.STATS.update(rested=2, breaker=1)
    first = run_report._write_report({"queued_drained": 1})
    second = run_report._write_report({"queued_drained": 1})
    with db.connect() as conn:
        rows = {
            rid: (body, meta)
            for rid, body, meta in conn.execute(
                "SELECT id, body, meta FROM items WHERE id = ANY(%s)", ([first, second],)
            ).fetchall()
        }
    body, meta = rows[first]
    assert meta["triage_rest"] == {"rested": 2, "breaker": 1}
    assert "triage_rest" not in body and "rested" not in body  # the body is search vocabulary
    assert "triage_rest" not in rows[second][1]


def test_a_run_start_clears_a_tripped_breaker():
    from kbworker import run_report

    triage_rest.STATS["breaker"] = 1
    assert triage_rest.NoVerdictGuard().tripped()
    run_report.reset_run_stats()
    assert not triage_rest.NoVerdictGuard().tripped()
