"""Extractor contribution telemetry and the read-only retrospective."""

from psycopg.types.json import Jsonb

from kbcore import ensemble_retrospective, report_meta
from kbcore.db import transaction
from kbworker import ensemble_yield
from kbworker.digest_capacity import capacity_lines
from kbworker.judging import EnsemblePlan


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
    }
    assert counts["extra"] == {
        "windows": 1,
        "candidates": 3,
        "usable": 2,
        "clusters": 2,
        "sole_survivors": 0,
        "judge_calls_saved": 1,
        "judge_rejected": 1,
    }
    assert "ensemble_yield" not in report_meta.body_scalars({"ensemble_yield": counts})
    assert capacity_lines({"ensemble_yield": counts}) == [
        "yield: primary 1.0, extra 0.0 sole kept/window"
    ]
    assert capacity_lines({}) == []
    ensemble_yield.reset()


def test_retrospective_reviews(kb):
    with transaction() as conn:
        for name, action in [("one", "keep"), ("two", "reject"), ("three", "duplicate")]:
            item_id = conn.execute(
                "INSERT INTO items (project, type, title, body, meta, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    "acme",
                    "note",
                    name,
                    name,
                    Jsonb({"extraction_pipeline": {"found_by": ["model-a"]}}),
                    "2026-11-01T00:00:00Z",
                ),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO review_queue (item_id, reason, detail) VALUES (%s, %s, %s)",
                (item_id, "unverified_extraction", Jsonb({"triage": {"action": action}})),
            )
    assert ensemble_retrospective.by_model() == [
        {
            "model": "model-a",
            "items": 3,
            "keep": 1,
            "reject": 1,
            "keep_rate": 0.5,
            "reject_rate": 0.5,
        }
    ]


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
