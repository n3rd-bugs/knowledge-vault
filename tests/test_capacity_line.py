"""The capacity line (PLAN.md §7.3): model time by step and model, the queue's text in
and out, and the two digest lines they render. The model is never called: replies are
fake bodies carrying Ollama's timing fields. The queue figures run on kb_test."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from kbcore import (
    extraction_stats,
    ingest_queue,
    llm_caps,
    llm_meter,
    queue_flow,
    report_meta,
)
from kbcore.db import transaction
from kbcore.ingest import ingest
from kbworker import backlog, capacity_stats, digest, drainstats, prep, run_report
from kbworker.digest_capacity import capacity_lines

S = 1_000_000_000  # Ollama reports durations in nanoseconds


def _reply(total: float, load: float = 0, prompt_tok: int = 0, gen_tok: int = 0) -> dict:
    return {
        "message": {"content": "{}"},
        "total_duration": int(total * S),
        "load_duration": int(load * S),
        "prompt_eval_duration": int(total * S / 4),
        "eval_duration": int(total * S / 2),
        "prompt_eval_count": prompt_tok,
        "eval_count": gen_tok,
    }


@pytest.fixture(autouse=True)
def _empty_meter():
    llm_meter.take()
    llm_meter.set_step(None)
    yield
    llm_meter.take()
    llm_meter.set_step(None)


def test_the_meter_adds_up_replies_per_step_kind_and_model():
    llm_meter.set_step("queued_drained")
    llm_meter.record("big:14b", _reply(10, load=4, prompt_tok=900, gen_tok=100), "extractor")
    llm_meter.record("big:14b", _reply(6, prompt_tok=600, gen_tok=50), "extractor")
    llm_meter.record("small:8b", _reply(2), "chat")
    llm_meter.set_step(None)
    llm_meter.record("small:8b", _reply(1), "chat")

    rows = llm_meter.take()
    assert [(r["step"], r["kind"], r["model"]) for r in rows] == [
        ("queued_drained", "extractor", "big:14b"),
        ("queued_drained", "chat", "small:8b"),
        ("other", "chat", "small:8b"),
    ], "most time first; a call outside any step counts as 'other'"
    big = rows[0]
    assert big["calls"] == 2 and big["total_s"] == 16.0 and big["load_s"] == 4.0
    assert big["prompt_s"] == 4.0 and big["gen_s"] == 8.0
    assert big["prompt_tok"] == 1500 and big["gen_tok"] == 150
    assert llm_meter.take() == [], "take() empties the table"


def test_a_body_without_timings_adds_a_call_and_nothing_else():
    llm_meter.record("m", None, "chat")  # no body at all: nothing
    llm_meter.record("m", {"total_duration": "soon", "eval_count": True}, "chat")
    (row,) = llm_meter.take()
    assert row["calls"] == 1 and row["total_s"] == 0.0 and row["gen_tok"] == 0


def test_every_chat_and_extractor_reply_is_metered_where_it_is_read():
    """llm_caps.reply is the one place both Ollama chat paths read a reply (kbcore.llm)."""
    payload = {"model": "judge:8b", "options": {"num_predict": 100}}
    assert llm_caps.reply(payload, _reply(3), "chat") == "{}"
    cut = _reply(5) | {"done_reason": "length", "eval_count": 100}
    assert llm_caps.reply(payload, cut, "chat") == "", "a cut reply still cost its time"
    llm_caps.take_counts()
    (row,) = llm_meter.take()
    assert (row["kind"], row["model"], row["calls"], row["total_s"]) == ("chat", "judge:8b", 2, 8.0)


def test_a_step_books_its_model_time_and_gives_the_outer_step_back(monkeypatch):
    monkeypatch.setattr(run_report, "check_lock", lambda: None)
    counts: dict = {}

    def inner():
        llm_meter.record("m", _reply(1), "chat")
        return 1

    def outer():
        llm_meter.record("m", _reply(2), "chat")
        run_report._run_step(counts, "inner_step", inner)
        llm_meter.record("m", _reply(4), "chat")  # back in the outer step
        raise RuntimeError("a failing step still restores the step")

    run_report._run_step(counts, "outer_step", outer)
    llm_meter.record("m", _reply(8), "chat")
    got = {r["step"]: r["total_s"] for r in llm_meter.take()}
    assert got == {"outer_step": 6.0, "inner_step": 1.0, "other": 8.0}


def test_the_embedder_is_told_apart_from_its_fallback(monkeypatch):
    import httpx

    from kbcore import embed
    from kbcore.config import settings

    importlib.reload(embed)  # the autouse fake replaces embed_texts; get the real one
    monkeypatch.setattr(settings, "kb_embed_url", "http://gpu-box.example.com:11434")
    monkeypatch.setattr(settings, "ollama_url", "http://localhost:11434")
    remote_up = True

    def post(url, **kw):
        if "gpu-box" in url and not remote_up:
            raise httpx.ConnectError("switched off")
        body = {"embeddings": [[0.1] * settings.kb_embed_dim], "total_duration": 2 * S}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    embed.embed_texts(["a chunk"])
    remote_up = False
    embed.embed_texts(["a chunk"])
    got = {r["kind"]: (r["calls"], r["total_s"]) for r in llm_meter.take()}
    assert got == {"embed": (1, 2.0), "embed-fallback": (1, 2.0)}
    importlib.reload(embed)  # forget the remote host's down mark


def test_figures_split_local_models_the_drain_and_the_embedder():
    rows = [
        {"step": "queued_drained", "kind": "extractor", "model": "a", "total_s": 50.0, "load_s": 5},
        {"step": "queued_drained", "kind": "chat", "model": "b", "total_s": 20.0, "load_s": 2},
        {"step": "summaries_written", "kind": "chat", "model": "a", "total_s": 10.0, "load_s": 0},
        {"step": "queued_drained", "kind": "embed", "model": "e", "total_s": 7.0, "load_s": 1},
    ]
    f = llm_meter.figures(rows, "queued_drained")
    assert f == {
        "model_s": 80.0,
        "load_s": 7.0,
        "drain_model_s": 70.0,
        "embed_s": 7.0,
        "by_model": {"a": 60.0, "b": 20.0},
    }


def _row(conn, size: int, status: str, created_ago, read_ago=None, attempts: int = 0) -> None:
    now = datetime.now(UTC)
    read_at = None if read_ago is None else now - read_ago
    conn.execute(
        "INSERT INTO ingest_queue (project, kind, content, content_hash, status, attempts,"
        " created_at, processed_at)"
        " VALUES ('capacity-test', 'session', %s, md5(random()::text), %s, %s, %s, %s)",
        ("x" * size, status, attempts, now - created_ago, read_at),
    )


def test_the_queue_figures_say_what_waits_what_was_read_and_when_it_is_empty(kb):
    day, hour = timedelta(days=1), timedelta(hours=1)
    with transaction() as conn:
        _row(conn, 1_000_000, "pending", 3 * day)  # waits, came in this week
        _row(conn, 2_000_000, "extracted", 2 * day, read_ago=hour / 2)  # in + read tonight
        _row(conn, 4_000_000, "extracted", 10 * day, read_ago=hour)  # read tonight, came earlier
        _row(conn, 1_000_000, "extracted", 2 * day, read_ago=3 * hour)  # read before tonight
        _row(conn, 9_000_000, "duplicate", day)  # never read, so never counted as in
        # failed, will be retried: still waiting; failed for good tonight: left the queue
        _row(conn, 500_000, "failed", day, read_ago=hour / 3, attempts=1)
        _row(conn, 500_000, "failed", day, read_ago=hour / 6, attempts=3)
    flow = queue_flow.queue_flow(datetime.now(UTC) - 90 * timedelta(minutes=1))
    assert (flow["pending_bytes"], flow["pending_rows"]) == (1_500_000, 2)
    assert 71.9 < flow["oldest_pending_h"] < 72.1
    assert (flow["read_run_bytes"], flow["read_run_rows"]) == (6_500_000, 3)
    assert flow["in_mb_per_day"] == round(5 / 7, 2) and flow["read_mb_per_day"] == round(7.5 / 7, 2)
    # 1.5 MB waits; 7.5 MB left and 5 MB came in over 7 days: 2.5/7 MB a day net, 4.2 days.
    assert flow["days_to_clear"] == 4.2


def test_a_growing_queue_has_no_day_it_is_empty(kb):
    with transaction() as conn:
        _row(conn, 3_000_000, "pending", timedelta(days=1))
    flow = queue_flow.queue_flow(datetime.now(UTC))
    assert flow["days_to_clear"] is None and flow["read_mb_per_day"] == 0.0


def test_the_report_keeps_the_figures_in_meta_and_out_of_the_body(kb):
    llm_meter.set_step("queued_drained")
    llm_meter.record("a", _reply(120, load=30), "extractor")
    llm_meter.set_step(None)
    with transaction() as conn:
        _row(conn, 2_000_000, "extracted", timedelta(days=1), read_ago=timedelta(minutes=5))
    counts = {
        "run_started_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "cohort_jobs": 2,
        "capacity_work": {
            "tokens": 4000,
            "attributed_bytes": 2000000,
            "sample_bytes": 4000000,
            "sample_windows": 4,
            "groups": 1,
        },
    }
    run_report._capacity(counts)
    cap = counts["capacity"]
    assert cap["read_run_mb"] == 2.0 and cap["drain_model_s"] == 120.0
    assert cap["drain_s_per_mb"] == 60 and cap["by_model"] == {"a": 120.0}
    assert cap["drain_s_per_window"] == 60 and cap["drain_s_per_ktok"] == 30
    assert "capacity_work" not in counts
    assert counts["llm_time"][0]["model"] == "a"
    body = report_meta.body_scalars(counts)
    assert "capacity" not in body and "llm_time" not in body, "the body is search vocabulary"


def test_the_report_is_written_even_when_the_queue_figures_fail(monkeypatch):
    def broken(_since):
        raise RuntimeError("db gone")

    monkeypatch.setattr(queue_flow, "queue_flow", broken)
    counts: dict = {}
    run_report._capacity(counts)
    assert "capacity" not in counts


CAP = {
    "pending_mb": 227.4,
    "oldest_pending_h": 74.0,
    "in_mb_per_day": 95.0,
    "read_mb_per_day": 80.2,
    "days_to_clear": None,
    "window_days": 7,
    "model_s": 22320.0,
    "load_s": 540.0,
    "drain_model_s": 17640.0,
    "drain_s_per_window": 41,
    "backlog_windows": 100,
    "backlog_drain_h": 1.1,
    "embed_s": 1080.0,
    "by_model": {"g4": 7560.0, "q3": 6480.0, "g3": 5400.0, "j": 1800.0, "s": 1080.0},
}


def test_the_digest_says_how_the_queue_and_the_models_did():
    queue, models = capacity_lines({"capacity": CAP})
    assert queue == (
        "queue: 227 MB waiting, oldest 3.1 d; backlog ~100 windows ~1.1 h; "
        "7-day in 95 MB/d, read 80 MB/d -> grows 15 MB/d"
    )
    assert models == (
        "models: 6.2 h, drain 41 s/window, loading 9 min; "
        "g4 2.1 h, q3 1.8 h, g3 1.5 h, +2 more 48 min; embed 18 min"
    )
    assert (queue + models).isascii(), "the push goes to a phone"
    emptying = capacity_lines({"capacity": CAP | {"days_to_clear": 4.04}})[0]
    assert emptying.endswith("-> empty in 4.0 d")
    empty = capacity_lines({"capacity": CAP | {"pending_mb": 0.0, "pending_rows": 0}})[0]
    assert empty == "queue: empty; backlog ~100 windows ~1.1 h; 7-day in 95 MB/d, read 80 MB/d"
    tiny = CAP | {"pending_mb": 0.04, "pending_rows": 1, "days_to_clear": 0.1}
    assert capacity_lines({"capacity": tiny})[0].startswith("queue: 0.04 MB waiting")
    short = {"model_s": 20.0, "load_s": 0, "by_model": {"g4": 20.0}, "drain_s_per_window": 2.5}
    assert capacity_lines({"capacity": short}) == ["models: 20 s, drain 2.5 s/window; g4 20 s"]


def test_a_run_without_the_figures_renders_no_capacity_line():
    assert capacity_lines({}) == []
    assert capacity_lines({"capacity": {"pending_mb": None, "model_s": 0}}) == []
    before = digest.digest_lines({"queued_drained": 3})
    assert not [x for x in before if x.startswith(("queue:", "models:"))]
    lines = digest.digest_lines({"queued_drained": 3, "capacity": CAP})
    i = lines.index("drained: 3")
    assert lines[i + 1].startswith("queue: ") and lines[i + 2].startswith("models: ")


def test_a_count_without_a_rate_still_names_the_waiting_windows():
    cap = {"pending_mb": 2, "backlog_windows": 10, "backlog_counted": True}
    assert capacity_lines({"capacity": cap}) == ["queue: 2.0 MB waiting; backlog 10 windows"]


def test_the_eval_sentinel_books_its_own_model_time(monkeypatch):
    """It runs outside _run_step (it fills counts itself), so it names its step itself."""
    from kbcore.config import settings
    from kbworker import eval_sentinel

    monkeypatch.setattr(settings, "kb_eval_in_consolidation", True)
    monkeypatch.setattr(
        eval_sentinel, "_run", lambda counts: llm_meter.record("e", _reply(1), "embed")
    )
    llm_meter.set_step("before")
    eval_sentinel.run_sentinel({})
    llm_meter.record("e", _reply(2), "embed")
    got = {r["step"]: r["total_s"] for r in llm_meter.take()}
    assert got == {"eval_sentinel": 1.0, "before": 2.0}


def test_partial_and_resumed_group_attribution():
    state = {"capacity": capacity_stats.group([{"content": "é" * 1000000}], 4)}
    stats = {}
    capacity_stats.landed(state, {"window_tokens": 1000}, stats)
    first = queue_flow.capacity_metrics(
        {"drain_model_s": 100, "pending_bytes": 2000000, "banked_windows": 1},
        stats["capacity_work"],
        1,
    )
    assert first["attributed_bytes"] == 500000
    assert first["drain_s_per_mb"] == 200
    assert first["windows_per_raw_mb"] == 2
    assert first["windows_per_raw_mb_groups"] == 1
    assert first["backlog_windows"] == 3, "one of the four waiting windows is already read"
    assert first["backlog_drain_h"] == 0.1, "3 x 100 s"
    capacity_stats.landed(state, {"window_tokens": 1000}, stats)
    assert stats["capacity_work"]["groups"] == 1
    resumed = {"capacity": capacity_stats.group([{"content": "é" * 1000000}], 4)}
    next_run = {}
    capacity_stats.landed(resumed, {"window_tokens": 1000}, next_run)
    assert next_run["capacity_work"]["attributed_bytes"] == 500000


def test_capacity_without_windows_has_no_rates():
    result = queue_flow.capacity_metrics({"drain_model_s": 20, "pending_bytes": 100}, {}, 0)
    assert result["drain_s_per_window"] is None
    assert result["drain_s_per_ktok"] is None
    assert result["drain_s_per_mb"] is None
    assert result["backlog_windows"] is None


@pytest.mark.parametrize("counted", [0, 2, None])
def test_the_backlog_uses_the_count_unless_it_ran_out_of_time(monkeypatch, counted):
    flow = {"pending_bytes": 1_000_000, "pending_mb": 1, "banked_windows": 1}
    monkeypatch.setattr(queue_flow, "queue_flow", lambda since: dict(flow))
    monkeypatch.setattr(queue_flow, "drain_deficit", lambda flow: None)
    monkeypatch.setattr(backlog, "count_windows", lambda seconds: counted)
    llm_meter.set_step("queued_drained")
    llm_meter.record("a", _reply(1800), "extractor")
    work = {"sample_bytes": 1_000_000, "sample_windows": 7}
    counts = {"cohort_jobs_read": 1, "capacity_work": work}
    run_report._capacity(counts)
    cap = counts["capacity"]
    windows = 6 if counted is None else counted
    assert cap["backlog_counted"] is (counted is not None)
    assert (cap["backlog_windows"], cap["backlog_drain_h"]) == (windows, windows / 2)
    mark = "~" if counted is None else ""
    assert f"backlog {mark}{windows} windows" in capacity_lines(counts)[0]
    assert "backlog_counted" not in report_meta.body_scalars(counts)


def test_on_battery_the_count_has_only_a_minute(monkeypatch):
    """On 26 December 2026 the estimate said 400 after a power cut, and 677 were waiting."""
    asked = []
    monkeypatch.setattr(queue_flow, "queue_flow", lambda since: {"pending_bytes": 100})
    monkeypatch.setattr(queue_flow, "drain_deficit", lambda flow: None)
    monkeypatch.setattr(backlog, "count_windows", lambda seconds: asked.append(seconds) or 9)
    counts = {
        "cohort_jobs_read": 1,
        "capacity_work": {"sample_bytes": 50, "sample_windows": 3},
    }
    run_report._capacity(dict(counts))
    run_report._capacity(paused := counts | {"stopped": {"drain": {"reason": "battery"}}})
    assert asked == [180, 60]
    assert paused["capacity"]["backlog_counted"] and paused["capacity"]["backlog_windows"] == 9


def test_the_count_skips_bad_text_and_discards_a_partial_count(monkeypatch, caplog):
    row = {"kind": "session", "content": "The pump stopped.", "meta": {}}
    groups = [
        {"group_uri": "session:bad", "rows": [{}]},
        {"group_uri": "session:good", "rows": [row]},
    ]
    monkeypatch.setattr(queue_flow, "waiting_texts", lambda: iter(groups))
    assert backlog.count_windows() == 1
    assert not caplog.records
    clock = iter([0, 10, 11, 179, 181])
    monkeypatch.setattr(backlog, "monotonic", lambda: next(clock))
    assert backlog.count_windows() is None


def test_the_count_and_the_drain_make_the_same_cut(monkeypatch, caplog):
    text = "".join(f"Line {i} of the pump log.\n" for i in range(3000))
    windows = prep._fit_windows(text.strip())
    done = [ingest_queue.window_hash(windows[0])]
    meta = {"extract_checkpoint": {"v": 2, "done": done}}
    row = {"id": 1, "kind": "session", "content": text, "meta": meta, "project": "acme"}
    uri = "session:pump"
    groups = [{"uri": uri, "group_uri": uri, "rows": [row]}]
    monkeypatch.setattr(queue_flow, "waiting_texts", lambda: groups)
    monkeypatch.setattr(prep, "_COHORT_STATS", {})
    monkeypatch.setattr(drainstats, "_COHORT_STATS", prep._COHORT_STATS)
    assert backlog.count_windows() == len(windows) - 1 > 0
    assert prep._COHORT_STATS == {} and not caplog.records
    jobs = prep._assemble_jobs(groups)
    assert [j["text"] for j in jobs] == windows[1:]
    assert prep._COHORT_STATS["cohort_windows_resumed"] == 1


def test_the_count_includes_todays_failure_and_groups_only_within_a_project(kb):
    uri = "session:acme"
    first = ingest_queue.enqueue("acme", "The pump", source_uri=uri).id
    other = ingest_queue.enqueue("other", "A different pump.", source_uri=uri).id
    second = ingest_queue.enqueue("acme", " stopped.", source_uri=uri).id
    assert not ingest_queue.mark_failed(other, "try again")
    alone = [ingest_queue.enqueue("acme", text).id for text in ("A.", "B.")]
    with transaction() as conn:
        for ids, value in ((alone, "session://"), ([first], f" {uri} ")):
            conn.execute(
                "UPDATE ingest_queue SET meta = %s WHERE id = ANY(%s)",
                (Jsonb({"source_uri": value}), ids),
            )
        _row(conn, 10, "failed", timedelta(days=1), attempts=ingest_queue.MAX_ATTEMPTS)
    assert queue_flow.waiting_groups() == [
        (uri, [first, second], False),
        (uri, [other], False),
        *((f"queue:session:{i}", [i], False) for i in alone),
    ]
    assert backlog.count_windows() == 4
    assert ingest_queue.enqueue("acme", "A.").id is None


def test_a_half_read_session_counts_only_its_unread_windows(kb):
    day = timedelta(days=1)
    with transaction() as conn:
        for _ in range(5):
            _row(conn, 1_000_000, "pending", day)
        _row(conn, 1_000_000, "extracted", day, read_ago=day / 2)
        ids = [r[0] for r in conn.execute("SELECT id FROM ingest_queue ORDER BY id").fetchall()]
        checkpoints = (
            {"v": 2, "done": ["a", "b", "c"]},
            {"v": 2, "done": ["a", "b"]},
            {"v": 2, "done": "3"},
            {"v": 2, "done": None},
            {"fp": "f", "done": [0, 1, 2]},  # the old form: the drain reads it all again
            {"v": 2, "done": ["a"]},  # on the row that is read
        )
        for qid, checkpoint in zip(ids, checkpoints, strict=True):
            conn.execute(
                "UPDATE ingest_queue SET meta = %s WHERE id = %s",
                (Jsonb({"extract_checkpoint": checkpoint}), qid),
            )
        conn.execute(  # a session that failed for good waits for nothing
            "INSERT INTO ingest_queue (project, kind, content, content_hash, status, attempts,"
            " meta) VALUES ('acme', 'session', 'x', 'h', 'failed', 3, %s)",
            (Jsonb({"extract_checkpoint": {"v": 2, "done": ["a", "b"]}}),),
        )
    flow = queue_flow.queue_flow(datetime.now(UTC))
    assert flow["pending_rows"] == 5 and flow["banked_windows"] == 5
    work = {"sample_bytes": 1_000_000, "sample_windows": 2}
    figures = queue_flow.capacity_metrics(flow | {"drain_model_s": 60}, work, 1)
    assert figures["backlog_windows"] == 5, "5 MB x 2 windows, 5 of them read"
    small = flow | {"drain_model_s": 60, "pending_bytes": 1_000_000}
    assert queue_flow.capacity_metrics(small, work, 1)["backlog_windows"] == 0, "never below 0"


FLOW = {
    "windows_per_raw_mb": 10,
    "drain_s_per_window": 60,
    "in_mb_per_day": 2,
    "drain_model_s": 1800,
}


def _report(days_ago: float, cap: object, run_h: float | None = None) -> None:
    """A nightly report written ``days_ago``, of a run that took ``run_h`` hours."""
    written = datetime.now(UTC) - timedelta(days=days_ago)
    meta = {"consolidation": True, "capacity": cap}
    if run_h is not None:
        meta["run_started_at"] = (written - timedelta(hours=run_h)).isoformat()
    item_id = ingest(
        "kb-system",
        "report",
        f"Consolidation report test {days_ago}",
        f"Nightly consolidation report {days_ago}",
        kind="chat",
        uri=f"report:test-{days_ago}",
        trust="verified",
        meta=meta,
    )
    with transaction() as conn:
        conn.execute("UPDATE items SET created_at = %s WHERE id = %s", (written, item_id))


def test_a_night_without_reading_uses_the_last_rate_only_for_the_wait(kb):
    _report(3, {"drain_s_per_window": 600})
    _report(2, {"drain_s_per_window": 1800})
    _report(1, {"drain_s_per_window": None})
    ingest_queue.enqueue("acme", "The pump stopped.")
    counts = {"cohort_jobs_read": 0}
    run_report._capacity(counts)
    cap = counts["capacity"]
    assert cap["backlog_counted"] and cap["backlog_windows"] == 1
    assert cap["backlog_drain_h"] == 0.5
    assert cap["drain_s_per_window"] is cap["drain_deficit_7d_h"] is None


def test_the_seven_day_deficit_reads_the_reports_of_the_week(kb):
    _report(6.1, {"drain_model_s": 3600})
    _report(2, {"drain_model_s": 1800})
    _report(3, "not an object")  # an odd old report is skipped, not fatal
    # 2 MB/d x 7 d x 10 windows/MB x 60 s = 8400 s in; 3600 + 1800 + 1800 s drained.
    assert queue_flow.drain_deficit(FLOW) == 0.3
    assert queue_flow.drain_deficit(FLOW | {"windows_per_raw_mb": None}) is None


def test_the_deficit_is_not_known_before_the_reports_reach_six_days_back(kb):
    assert queue_flow.drain_deficit(FLOW) is None
    for day in (1, 2, 3, 5.9):
        _report(day, {"drain_model_s": 1800})
    assert queue_flow.drain_deficit(FLOW) is None, "seven days of intake, five of drain"
    _report(6.5, "written before the figures existed")
    assert queue_flow.drain_deficit(FLOW) is None


def test_an_eighth_run_never_stands_against_seven_days_of_intake(kb):
    """Last week's report was written later in the day than tonight's."""
    for day in range(1, 7):
        _report(day, {"drain_model_s": 600}, run_h=6)
    seven = queue_flow.drain_deficit(FLOW)
    assert seven == round((8400 - 6 * 600 - 1800) / 3600, 1)
    _report(6.9, {"drain_model_s": 36000}, run_h=6)
    assert queue_flow.drain_deficit(FLOW) == seven


def test_a_report_without_a_usable_start_counts_from_its_writing():
    written = datetime.now(UTC)
    for bad in (None, "", "yesterday", "2026-12-20T01:30:00"):
        assert queue_flow._run_start(bad, written) == written


def test_the_rejection_rate_counts_each_window_once(kb):
    """One session of two windows (4 saved, 1 refused), one that saved nothing, one half read."""
    now = datetime.now(UTC)
    with transaction() as conn:
        for _ in range(5):
            _row(conn, 10, "pending", timedelta(days=1))
        _row(conn, 10, "extracted", timedelta(days=9), read_ago=timedelta(days=8))
        ids = [r[0] for r in conn.execute("SELECT id FROM ingest_queue ORDER BY id").fetchall()]
        conn.execute(
            "UPDATE ingest_queue SET saved_count = 1, rejected_count = 99 WHERE id = %s", (ids[5],)
        )
        for n in range(4):  # what each saved item's review row carries
            item_id = conn.execute(
                "INSERT INTO items (project, type, title, body) VALUES ('acme', 'note', %s, %s)"
                " RETURNING id",
                (f"n{n}", f"n{n}"),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO review_queue (item_id, reason, detail)"
                " VALUES (%s, 'unverified_extraction', %s)",
                (item_id, Jsonb({"rejected_count": 1})),
            )
    assert run_report._rejection_rate() is None, "nothing read this week, and no division by 0"
    ingest_queue.mark_group_extracted(ids[:2], 4, 1)
    assert run_report._rejection_rate() == 0.2
    ingest_queue.mark_group_extracted([ids[2]], 0, 3)
    banked = [ingest_queue.window_hash("a window")]
    ingest_queue.save_window_checkpoint(ids[3], done=banked, saved=2, rejected=2)
    assert extraction_stats.extraction_stats() == (6, 6)
    old = {"at": (now - timedelta(days=8)).isoformat(), "saved": 50, "rejected": 50}
    odd = {"at": now.isoformat(), "saved": "many", "rejected": None}
    for cp in (old, odd, "not an object"):
        with transaction() as conn:
            conn.execute(
                "UPDATE ingest_queue SET meta = %s WHERE id = %s",
                (Jsonb({"extract_checkpoint": cp}), ids[4]),
            )
        assert extraction_stats.extraction_stats() == (6, 6), cp
