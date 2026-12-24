"""Extractor contribution telemetry and the read-only retrospective."""

import uuid
from datetime import UTC, datetime

import pytest
from psycopg.types.json import Jsonb
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import (
    ensemble_retrospective,
    llm,
    report_meta,
    review,
    review_apply,
    review_apply_rows,
    review_auto,
    review_batch,
    review_expire,
    review_promote,
    review_triage,
)
from kbcore.config import settings
from kbcore.db import transaction
from kbcore.errors import ExtractionFailed
from kbworker import ensemble, ensemble_yield
from kbworker.digest_capacity import capacity_lines
from kbworker.judging import EnsemblePlan
from tests.review_batch_notes import answer, carried_out


def test_yield_arithmetic_and_digest():
    ensemble_yield.reset()
    plan = EnsemblePlan(
        text="",
        primary="primary",
        pending=[],
        partial={"candidates": {"primary": 2, "extra": 3}, "usable": {"primary": 2, "extra": 2}},
        plan=[
            {"found_by": ["primary"], "survives": True},
            {"found_by": ["primary", "extra"], "survives": True},
            {"found_by": ["extra"], "survives": False},
        ],
    )
    ensemble_yield.record([plan])
    counts = ensemble_yield.snapshot()
    assert counts["primary"] == {
        "windows": 1,
        "candidates": 2,
        "usable": 2,
        "clusters": 2,
        "sole_survivors": 1,
        "judge_calls_saved": 0,
        "judge_rejected": 0,
        "judge_doubted": 0,
        "judge_no_verdict": 0,
    }
    assert counts["extra"] == {
        "windows": 1,
        "candidates": 3,
        "usable": 2,
        "clusters": 2,
        "sole_survivors": 0,
        "judge_calls_saved": 1,
        "judge_rejected": 1,
        "judge_doubted": 0,
        "judge_no_verdict": 0,
    }
    assert "ensemble_yield" not in report_meta.body_scalars({"ensemble_yield": counts})
    assert capacity_lines({"ensemble_yield": counts}) == [
        "yield: primary 1.0, extra 0.0 sole kept/window"
    ]
    assert capacity_lines({}) == []
    ensemble_yield.reset()


def test_a_silent_judge_is_not_booked_as_a_rejection_and_a_doubt_is_counted(monkeypatch):
    """The figures decide which extra extractor stays: a judge that ran out of room must not
    count against the model that found the item."""
    primary = settings.kb_extract_model
    monkeypatch.setattr(settings, "kb_extract_ensemble", "extra")
    monkeypatch.setattr(settings, "kb_ensemble_secondary_judge", "second")
    said = {"doubted": False, "backed": True, "refused": False}  # any other: no verdict

    def judge(title, body, transcript, *, judge_model=None, keep_alive=None):
        if title not in said:
            raise ExtractionFailed("verifier returned unparseable output")
        return {"supported": said[title], "reason": ""}

    monkeypatch.setattr(llm, "verify_item", judge)
    text = "One sentence that every item of this window is taken from."
    found = {
        primary: ["doubted", "backed", "silent on the primary's"],
        "extra": ["refused", "silent on the extra's"],
    }
    items = {
        model: [{"title": t, "body": t, "quote": text, "tags": []} for t in titles]
        for model, titles in found.items()
    }
    ensemble_yield.reset()
    report = ensemble.run_ensemble(text, "acme", "test://yield", pre_extracted=items)
    counts = ensemble_yield.snapshot()
    ensemble_yield.reset()
    keys = ("sole_survivors", "judge_rejected", "judge_doubted", "judge_no_verdict")
    assert [counts[primary][k] for k in keys] == [3, 0, 1, 1]
    assert [counts["extra"][k] for k in keys] == [0, 1, 0, 1]
    assert (report["rejected_reps"], report["no_verdict_reps"]) == (1, 1)
    assert capacity_lines({"ensemble_yield": counts}) == [
        f"yield: {primary} 3.0, extra 0.0 sole kept/window; judges silent on 2"
    ]


OLD = "2026-11-01T00:00:00+00:00"  # after the primary swap, past every waiting time


def _found(action: str | None, *, trust: str = "unverified") -> tuple[int, int]:
    """One item that only model-a found, with its open review row and stored verdict."""
    title = uuid.uuid4().hex
    with transaction() as conn:
        source_id = conn.execute(
            "INSERT INTO sources (kind, uri, project, content_hash, trust) "
            "VALUES ('chat', %s, 'acme', %s, %s) RETURNING id",
            (title, title, trust),
        ).fetchone()[0]
        item_id = conn.execute(
            "INSERT INTO items (project, type, title, body, meta, created_at, source_id) "
            "VALUES ('acme', 'note', %s, %s, %s, %s, %s) RETURNING id",
            (
                title,
                title,
                Jsonb({"extraction_pipeline": {"found_by": ["model-a"]}}),
                OLD,
                source_id,
            ),
        ).fetchone()[0]
        detail = {"triage": {"action": action, "at": OLD}} if action else {}
        qid = conn.execute(
            "INSERT INTO review_queue (item_id, reason, detail) "
            "VALUES (%s, 'unverified_extraction', %s) RETURNING id",
            (item_id, Jsonb(detail)),
        ).fetchone()[0]
    return item_id, qid


def _counts(side: str) -> tuple[int, ...]:
    """Keep and reject, for the machine also duplicate."""
    (row,) = ensemble_retrospective.by_model()
    keys = ("keep", "reject", "duplicate") if side == "machine" else ("keep", "reject")
    return tuple(row[side][key] for key in keys)


def test_every_action_triage_stores_has_a_column():
    assert set(ensemble_retrospective.LABELS) == set(llm.TRIAGE_ACTIONS)


def test_open_triage_verdicts_count_under_their_stored_names(kb):
    for action in llm.TRIAGE_ACTIONS:
        _found(action)
    _found(None)  # nobody has looked at it: no verdict, but an item
    none = {"keep": 0, "reject": 0, "keep_rate": None, "reject_rate": None}
    seen = {"keep": 1, "reject": 1, "duplicate": 1, "keep_rate": 0.5, "reject_rate": 0.5}
    assert ensemble_retrospective.by_model() == [
        {"model": "model-a", "items": 4, "owner": none, "machine": seen}
    ]


def test_re_sent_copies_that_a_repair_archived_are_nobodys_rejection(kb):
    from kbcore import resend_repair_items

    ids = [_found("keep")[0] for _ in range(2)]
    resend_repair_items.archive_items(ids, reason="re-sent", archived={}, repair={"id": "r1"})
    assert _counts("owner") == (0, 0) and _counts("machine") == (2, 0, 0)


def test_a_rejection_the_pass_applied_counts_until_it_is_undone(kb):
    item_id, _ = _found("reject_noise")
    assert review_apply.auto_apply_rejects()["applied_noise"] == 1
    with transaction() as conn:
        status = conn.execute("SELECT status FROM items WHERE id = %s", (item_id,)).fetchone()[0]
    assert status == "archived"
    assert _counts("machine") == (0, 1, 0)
    assert _counts("owner") == (0, 0), "archived by the machine is not the owner's word"
    assert review_apply.undo_auto_applied(datetime(2026, 1, 1, tzinfo=UTC))
    assert _counts("machine") == (0, 0, 0) and _counts("owner") == (0, 0)


@pytest.mark.parametrize("retired_as", ["superseded", "archived"])
def test_an_undone_rejection_stays_undone_when_the_item_retires_later(kb, retired_as):
    item_id, qid = _found("reject_noise")
    review_apply.auto_apply_rejects()
    review_apply.undo_auto_applied(datetime(2026, 1, 1, tzinfo=UTC))
    with transaction() as conn:
        conn.execute("UPDATE items SET status = %s WHERE id = %s", (retired_as, item_id))
    assert review_auto.close_moot_rows() == 1
    with transaction() as conn:
        stamp = conn.execute(
            "SELECT detail->'auto_resolution' FROM review_queue WHERE id = %s", (qid,)
        ).fetchone()[0]
    assert stamp["kind"] == "item_retired" and stamp["undone_at"]
    assert _counts("machine") == (0, 0, 0) and _counts("owner") == (0, 0)


def test_what_a_person_decided_stands_apart_and_overrules_the_machine(kb):
    review.promote(_found("reject_noise")[1])  # overruled: a keep, and no rejection
    review.reject(_found("reject_noise")[1])  # both say so
    review.dismiss(_found("reject_noise")[1])  # set aside: no rejection, no verdict
    review.dismiss(_found("reject_duplicate")[1])
    review.reject(_found(None)[1])  # the machine never saw it
    review.promote(_found("keep")[1])
    assert _counts("owner") == (2, 2)
    assert _counts("machine") == (1, 1, 0)


def test_suggestions_applied_in_bulk_stay_the_machines_opinion(kb):
    canonical, _ = _found(None)
    _found("keep")
    _found("reject_noise")
    _, qid = _found("reject_duplicate")
    with transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET detail = jsonb_set(detail, '{triage,dup_of}', %s) "
            "WHERE id = %s",
            (Jsonb(canonical), qid),
        )
    assert not [o for _, o in review_triage.apply_triage() if o.startswith("error")]
    assert _counts("owner") == (0, 0)
    assert _counts("machine") == (1, 1, 1)


def test_the_bulk_reject_command_leaves_the_same_mark(kb):
    _found("reject_noise")
    done = CliRunner().invoke(
        app, ["review", "bulk", "--suggested-rejects", "--apply"], input="y\n"
    )
    assert done.exit_code == 0 and "1 archived" in done.output
    assert _counts("owner") == (0, 0)
    assert _counts("machine") == (0, 1, 0)


def test_a_later_promotion_does_not_hide_the_machines_keep(kb):
    item_id, _ = _found("keep")
    with transaction() as conn:
        conn.execute("UPDATE review_queue SET created_at = %s", (OLD,))
    assert review_expire.expire_quiet_rows(1)["expired"] == 1
    assert _counts("machine") == (1, 0, 0) and _counts("owner") == (0, 0)
    assert "minted" in review_promote.promote_batch([item_id])[0][1]
    assert _counts("machine") == (1, 0, 0) and _counts("owner") == (1, 0)


def test_the_queue_is_read_once_however_many_items_there_are(kb):
    """Tens of thousands of items: one pass, not a lookup for each of them."""
    for _ in range(3):
        _found("keep")
    with transaction() as conn:
        rows = ensemble_retrospective._query(conn, "EXPLAIN (ANALYZE, FORMAT JSON) ")
    plan = rows[0][0][0]["Plan"]

    def scans(node):
        if node.get("Relation Name") == "review_queue":
            yield node["Actual Loops"]
        for child in node.get("Plans", []):
            yield from scans(child)

    assert list(scans(plan)) == [1]


def test_a_cluster_winner_is_a_keep_and_a_waiting_mark_is_not_a_closure(kb):
    review_apply_rows.close_cluster_winner(_found("reject_duplicate")[1])
    assert _counts("machine") == (1, 0, 0)
    qid = _found("reject_duplicate")[1]
    review_apply_rows.mark_triage_unresolvable(qid, "dup_target_dead")
    assert _counts("machine") == (1, 0, 1)
    review.reject(qid)  # the stamp stays on the row that the owner then closes
    assert _counts("owner") == (0, 1)


def test_the_verdicts_of_a_strong_model_count_for_nobody(kb, monkeypatch):
    """The owner started the batch but did not read the notes, and the local model did not
    judge them."""
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", False)
    words = {_found(None)[0]: word for word in ("keep", "noise: empty", "confirm: useful")}
    by_the_local_model, _ = _found("keep")
    code = review_batch.open_batch().code
    assert carried_out(answer(code, {**words, by_the_local_model: "old: is over"})) == 0
    assert _counts("owner") == (0, 0)
    assert _counts("machine") == (1, 0, 0), "what it said itself still counts"


def test_report_keeps_yield_in_meta(kb):
    from kbcore.db import connect
    from kbworker import run_report

    ensemble_yield.reset()
    plan = EnsemblePlan(
        text="",
        primary="model-a",
        pending=[],
        plan=[],
        partial={"candidates": {"model-a": 2}, "usable": {"model-a": 1}},
    )
    ensemble_yield.record([plan])
    report_id = run_report._write_report({})
    with connect() as conn:
        body, meta = conn.execute(
            "SELECT body, meta FROM items WHERE id = %s", (report_id,)
        ).fetchone()
    assert "ensemble_yield" not in body and "model-a" not in body
    assert meta["ensemble_yield"]["model-a"]["usable"] == 1
    ensemble_yield.reset()
