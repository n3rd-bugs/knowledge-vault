"""A night that broke must not read like a quiet one in the owner's push.

Whole runs through ``consolidate.main()`` on the real test database: a step that raises,
models that do not answer, a search test that does not run. Each leaves a seeded 0 in the
report, so the push has to say it. Only Ollama and the push channel are replaced.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from kbcore import (
    db,
    embed,
    eval_harness,
    ingest_queue,
    items,
    llm,
    notify,
    reembed,
    review_triage,
    triage_rest,
)
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable, ExtractionFailed, ExtractorUnavailable, KBError
from kbcore.ingest import ingest
from kbcore.review import queue_review
from kbworker import (
    consolidate,
    digest,
    digest_fleet_lines,
    digest_health_lines,
    eval_sentinel,
    run_report,
    sessions,
    tail_steps,
    weekly_render,
)

FAKE_QUESTION = "which invented acme setting stops the globex pump"
GOLDEN = [{"q": FAKE_QUESTION, "expect_substr": ["x"]}]
PKT = timezone(timedelta(hours=5))
MISSES = {"total": 0, "distinct": 0}


@pytest.fixture(autouse=True)
def _run_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "kb_raw", tmp_path / "raw")
    monkeypatch.setattr(settings, "kb_eval_in_consolidation", False)
    monkeypatch.setattr(settings, "kb_weekly_report", False)
    monkeypatch.setattr(settings, "kb_drain_deadline", "")
    monkeypatch.setattr(settings, "kb_triage_topup_until", "")
    consolidate.reset_stop_cache()
    consolidate._STOP_LOG.clear()
    yield
    consolidate._STOP_LOG.clear()


@pytest.fixture()
def pushes(monkeypatch):
    """Every push as ``(lines, title, priority)``."""
    sent: list[tuple[list[str], str, str]] = []

    def push(lines, *, title="KB nightly", priority="default", page=""):
        assert page == "/status"
        sent.append((list(lines), title, priority))
        return True

    monkeypatch.setattr(notify, "push_digest", push)
    return sent


def _untriaged(tag: str) -> int:
    item = ingest("acme", "note", f"note {tag}", f"body {tag}", trust="unverified", uri=tag)
    return queue_review(item, "unverified_extraction", {"rejected_count": 0})


def _report_meta(counts: dict) -> dict:
    return items.get_item(counts["report_item_id"]).meta


# --- a step that raises -----------------------------------------------------------


def test_a_step_that_raises_is_named_and_its_zero_is_not_printed(kb, monkeypatch, pushes):
    def broken(*_a, **_k):
        raise TypeError("a required argument is missing")

    monkeypatch.setattr(consolidate.review_triage, "run_triage", broken)
    monkeypatch.setattr(consolidate, "_summaries", broken)

    counts = consolidate.main()

    assert counts["steps_failed"] == ["review_triaged", "summaries_written"]
    assert counts["review_triaged"] == 0, "the seeded 0 stays in the report"
    assert _report_meta(counts)["steps_failed"] == ["review_triaged", "summaries_written"]
    ((lines, title, priority),) = pushes
    assert lines[0] == (
        "ALERT: failed step(s): review_triaged, summaries_written "
        "(journalctl --user -u kb-consolidate)"
    )
    assert not any(line.startswith("triaged:") for line in lines)
    assert "drained: 0" in lines, "a step that worked and found nothing still says so"
    assert (title, priority) == ("KB ALERT", "high")


def _backed_up() -> None:
    """The records that a good backup and a good restore drill leave behind."""
    now = datetime.now(UTC).isoformat()
    ok = {"state": "ok", "at": now}
    backup = {"result": "ok", "ended_at": now, "last_dump_at": now, "settings": ok}
    settings.kb_state_dir.mkdir(exist_ok=True)
    (settings.kb_state_dir / "backup-last.json").write_text(json.dumps(backup))
    drill = {"result": "pass", "mode": "local", "time": now}
    (settings.kb_state_dir / "restore-drill.json").write_text(json.dumps(drill))


def test_a_night_without_a_failure_stays_an_ordinary_push(kb, pushes):
    _backed_up()

    counts = consolidate.main()

    assert "steps_failed" not in counts
    ((lines, title, priority),) = pushes
    assert "Nothing new to read." in lines
    assert "triaged: 0" not in lines and _report_meta(counts)["review_triaged"] == 0
    assert not [ln for ln in lines if "ALERT" in ln]
    assert (title, priority) == ("KB: the night was good", "default")


def test_a_report_without_vectors_reaches_the_phone_and_is_embedded_later(kb, monkeypatch, pushes):
    _backed_up()

    def down(*args, **kwargs):
        raise EmbedderUnavailable("no host answered")

    with monkeypatch.context() as patch:
        patch.setattr(embed, "embed_texts", down)
        counts = consolidate.main()
        report = items.get_item(counts["report_item_id"])
        assert report.meta["report_embedding_deferred"] and "step_secs" in report.meta
        assert "queued_drained: 0" in report.body
        again = ingest(
            report.project, "report", report.title, report.body, kind="chat", uri=report.source_uri
        )
        assert again is None
        with pytest.raises(EmbedderUnavailable):
            ingest("acme", "note", "a note", "its own text", defer_report_embedding=True)

    ((lines, title, priority),) = pushes
    assert lines[0] == "ALERT: embedder did not answer, report saved without vectors"
    assert (title, priority) == ("KB ALERT", "high")
    with db.connect() as conn:
        chunks = conn.execute(
            "SELECT text, embedding, embed_model FROM chunks WHERE item_id = %s", (report.item_id,)
        ).fetchall()
    assert chunks and all(
        text and vector is None and model is None for text, vector, model in chunks
    )
    assert reembed.reembed() == len(chunks)
    with db.connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM chunks WHERE item_id = %s AND embedding IS NOT NULL "
            "AND embed_model = %s",
            (report.item_id, settings.kb_embed_model),
        ).fetchone()[0] == len(chunks)


def test_a_night_without_a_backup_is_a_broken_one(kb, pushes, monkeypatch):
    """No unit failed, because none ran: the morning push is the only one to say it."""
    monkeypatch.setattr(settings, "kb_weekly_day", "never")

    counts = consolidate.main()

    ((lines, title, priority),) = pushes
    assert lines[0] == "ALERT: no backup record"
    assert "backup: drill: no record" in lines
    assert (title, priority) == ("KB ALERT", "high")
    meta = _report_meta(counts)
    assert meta["backup"] == meta["restore_drill"] == {"missing": True}


@pytest.mark.parametrize(
    ("limit", "pending", "alarm"),
    [
        (20000, 16000, False),
        (20000, 19999, False),
        (20000, 20000, True),
        (20000, 20001, True),
        (0, 20000, False),
    ],
)
def test_only_a_full_queue_leads_and_raises_the_push(monkeypatch, pushes, limit, pending, alarm):
    monkeypatch.setattr(digest_fleet_lines, "MAX_PENDING", limit)
    monkeypatch.setattr(settings, "kb_disk_alert_pct", 80)
    counts = {
        "ingest_queue_pending": pending,
        "disk_pct": 97,
        "untriaged_expiring_7d": 2,
        "fleet_silent": [{"host": "acme"}],
        "auto_apply_counts": {"triage_unresolvable": 1},
    }
    assert digest.push_run_digest(counts)
    ((lines, title, priority),) = pushes
    if not alarm:
        assert (title, priority) == ("KB: the night was good", "default")
        assert sum("new text is refused" in line for line in lines) == int(limit > 0)
        assert lines[0] == "Needs you: 1 note that only you can settle."
        return
    assert (title, priority) == ("KB ALERT", "high")
    assert lines[0].startswith("QUEUE DEPTH:")
    assert sum(line.startswith("QUEUE DEPTH:") for line in lines) == 1
    assert lines.index("triage stuck (needs owner): 1") < lines.index(
        "ALERT: disk 97% full - free space before writes fail"
    )


# --- a disk that fills ------------------------------------------------------------


def _disks(monkeypatch, tmp_path, raw: int, backups: int | None) -> None:
    """KB_RAW on a disk that is ``raw`` % full; KB_BACKUPS on its own one, unless None."""
    places = {"raw": (1, raw), "backups": (1, raw) if backups is None else (2, backups)}
    for name in places:
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setattr(settings, f"kb_{name}", tmp_path / name)
    real = type(tmp_path).stat

    def stat(self, **how):
        if self.parent == tmp_path and self.name in places:
            return SimpleNamespace(st_dev=places[self.name][0], st_mode=real(self).st_mode)
        return real(self, **how)

    monkeypatch.setattr(type(tmp_path), "stat", stat)
    monkeypatch.setattr(
        run_report.shutil,
        "disk_usage",
        lambda p: SimpleNamespace(used=places[p.name][1], total=100),
    )


@pytest.mark.parametrize(
    ("raw", "backups", "line"),
    [
        (79, None, None),
        (80, None, "Needs you: disk 80% full"),
        (60, 91, "Needs you: backups disk 91% full"),
        (85, 91, "Needs you: disk 85% full, backups disk 91% full"),
    ],
)
def test_a_disk_that_fills_is_one_alert_line(kb, monkeypatch, tmp_path, pushes, raw, backups, line):
    """The percentage was measured every night, and nothing read it."""
    _backed_up()
    _disks(monkeypatch, tmp_path, raw, backups)
    monkeypatch.setattr(settings, "kb_disk_alert_pct", 80)

    counts = consolidate.main()

    ((lines, title, _priority),) = pushes
    assert [ln for ln in lines if "disk" in ln] == (
        [line + " - free space before writes fail"] if line else []
    )
    assert title == "KB: the night was good"
    report = items.get_item(counts["report_item_id"])
    assert report.meta["disk_pct"] == raw
    assert report.meta.get("backups_disk") == (None if backups is None else {"pct": backups})
    assert "backups_disk" not in report.body, "the body is search vocabulary"


def test_the_disk_alert_can_be_moved_or_switched_off(monkeypatch):
    monkeypatch.setattr(settings, "kb_disk_alert_pct", 90)
    assert digest_health_lines.disk_lines({"disk_pct": 89.9}) == []
    assert digest_health_lines.disk_lines({"disk_pct": 90.0}) == [
        "ALERT: disk 90% full - free space before writes fail"
    ]
    monkeypatch.setattr(settings, "kb_disk_alert_pct", 0)
    assert digest_health_lines.disk_lines({"disk_pct": 100.0}) == []


def test_a_backup_disk_that_went_away_does_not_cost_the_report(monkeypatch, tmp_path):
    _disks(monkeypatch, tmp_path, 60, 91)
    real = run_report.shutil.disk_usage

    def usage(p):
        if p.name == "backups":
            raise OSError("Input/output error")
        return real(p)

    monkeypatch.setattr(run_report.shutil, "disk_usage", usage)
    assert run_report._disk_use() == {"disk_pct": 60.0}


def test_a_failed_drain_hides_both_of_its_counts():
    lines = digest.digest_lines(
        {"steps_failed": ["queued_drained"], "queued_drained": 0, "queued_items_saved": 0}
    )
    assert len(lines) == 1 and lines[0].startswith("ALERT: failed step(s): queued_drained ")


@pytest.mark.parametrize(("judged", "shown"), [(0, False), (3, True)])
def test_pairs_judged_before_the_step_failed_are_a_true_number(judged, shown):
    lines = digest.digest_lines(
        {"steps_failed": ["contradictions_queued"], "contradiction_pairs_judged": judged}
    )
    assert (f"judged pairs: {judged}" in lines) is shown


# --- models that do not answer ----------------------------------------------------


def test_a_night_without_models_says_what_was_left(kb, monkeypatch, pushes):
    monkeypatch.setattr(settings, "kb_drain_cohort", 1)
    for n in range(2):
        ingest_queue.enqueue("acme", f"User: q{n}\nAssistant: a{n}", kind="session")
    for n in range(3):
        _untriaged(f"open{n}")

    def down(*_a, **_k):
        raise ExtractorUnavailable("connection refused")

    monkeypatch.setattr(sessions, "extract_and_ingest", down)
    monkeypatch.setattr(llm, "triage_extraction", down)

    counts = consolidate.main()

    assert counts["cohort_windows_deferred"] == 2
    assert counts["stopped"]["review_triaged"] == {"reason": "model unavailable", "deferred": 3}
    ((lines, title, priority),) = pushes
    assert "ALERT: a model did not answer: 2 window(s) not read, triage stopped" in lines
    assert (title, priority) == ("KB ALERT", "high")
    assert ingest_queue.queue_depth() == 2, "the rows wait for the next night"


@pytest.mark.parametrize(
    ("error", "windows"),
    [(EmbedderUnavailable("down"), 1), (ExtractionFailed("unparseable"), 0)],
)
def test_only_an_unreachable_model_counts_as_an_outage(kb, monkeypatch, error, windows):
    """A window whose content fails is retried tomorrow and stays report-only."""
    monkeypatch.setattr(settings, "kb_drain_cohort", 1)
    ingest_queue.enqueue("acme", "User: q\nAssistant: a", kind="session")

    def fail(*_a, **_k):
        raise error

    monkeypatch.setattr(sessions, "extract_and_ingest", fail)
    consolidate._drain_ingest_queue()

    stats = dict(consolidate._COHORT_STATS)
    assert stats["cohort_windows_deferred"] == windows
    assert any("did not answer" in line for line in digest.digest_lines(stats)) is bool(windows)


def test_the_push_is_tried_again_when_the_line_is_down(monkeypatch):
    """Around a power cut the line is often gone for a minute. The report is stored and looks
    fresh, so nobody would ever send the alert again."""
    pauses: list[float] = []
    titles: list[str] = []
    answers: list = []

    def post(url, *, headers, **_k):
        titles.append(headers["Title"])
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(notify.httpx, "post", post)
    monkeypatch.setattr(notify.time, "sleep", pauses.append)
    monkeypatch.setattr(settings, "kb_notify_url", "https://ntfy.example.com")
    monkeypatch.setattr(settings, "kb_notify_topic", "kb")
    counts = {"steps_failed": ["review_triaged"], "queued_drained": 3}

    answers[:] = [httpx.ConnectError("no route"), 503, 200]
    assert digest.push_run_digest(counts) is True
    assert pauses == [20.0, 60.0] and titles == ["KB ALERT"] * 3

    # it may have arrived, or it was refused: once more would be a second message, or useless
    for answer in (httpx.ReadTimeout("slow"), 403):
        pauses.clear()
        answers[:] = [answer]
        assert digest.push_run_digest(counts) is False
        assert pauses == [] and answers == []


# --- why triage stood down --------------------------------------------------------


@pytest.mark.parametrize("reason", ["deadline", "battery", "triage-share"])
def test_triage_notes_the_reason_its_guard_gave(kb, reason):
    for n in range(2):
        _untriaged(f"guard{n}")

    assert tail_steps.triage_step(50, lambda: reason) == 0

    assert consolidate._STOP_LOG == {"review_triaged": {"reason": reason, "deferred": 2}}


def test_triage_that_finishes_its_batch_notes_nothing(kb, monkeypatch):
    _untriaged("fine")
    verdict = {"action": "keep", "dup_of": None, "rationale": "r"}
    monkeypatch.setattr(llm, "triage_extraction", lambda *_a, **_k: dict(verdict))

    assert tail_steps.triage_step(50, lambda: None) == 1
    assert consolidate._STOP_LOG == {}


def test_triage_notes_that_its_replies_were_useless(kb, monkeypatch):
    for n in range(5):
        _untriaged(f"mute{n}")
    monkeypatch.setattr(llm, "triage_extraction", lambda *_a, **_k: None)

    assert tail_steps.triage_step(50, lambda: None) == 0

    left = 5 - triage_rest.BREAKER_CONSECUTIVE
    assert consolidate._STOP_LOG["review_triaged"] == {"reason": "no verdict", "deferred": left}


def test_the_topup_notes_a_model_that_went_away(kb, monkeypatch):
    _untriaged("late")
    cutoff = datetime.now() + timedelta(hours=1)
    monkeypatch.setattr(tail_steps, "_topup_cutoff", lambda: cutoff)

    def down(*_a, **_k):
        raise ExtractorUnavailable("connection refused")

    monkeypatch.setattr(llm, "triage_extraction", down)

    assert tail_steps.review_triaged_topup({}, lambda: None) == 0

    stop = {"reason": "model unavailable", "deferred": 1}
    assert consolidate._STOP_LOG == {"review_triaged_topup": stop}
    assert digest_health_lines.health_alert_lines({"stopped": dict(consolidate._STOP_LOG)}) == [
        "ALERT: a model did not answer: triage stopped"
    ]


def _open_topup(monkeypatch, slice_size: int) -> None:
    cutoff = datetime.now() + timedelta(hours=1)
    monkeypatch.setattr(tail_steps, "_topup_cutoff", lambda: cutoff)
    monkeypatch.setattr(settings, "kb_triage_topup_slice", slice_size)


def test_one_lost_model_call_does_not_end_the_topup(kb, monkeypatch):
    """The next slice asks again: hours of a free card must not hang on one timeout."""
    for n in range(6):
        _untriaged(f"blip{n}")
    _open_topup(monkeypatch, 4)
    calls: list[int] = []

    def blip(*_a, **_k):
        calls.append(1)
        if len(calls) == 3:
            raise ExtractorUnavailable("read timeout")
        return {"action": "keep", "dup_of": None, "rationale": "r"}

    monkeypatch.setattr(llm, "triage_extraction", blip)
    counts: dict = {}

    assert tail_steps.review_triaged_topup(counts, lambda: None) == 6
    assert consolidate._STOP_LOG == {}, "the model answered again: no outage to report"


def test_a_model_that_dies_during_the_topup_still_ends_it(kb, monkeypatch):
    for n in range(6):
        _untriaged(f"dies{n}")
    _open_topup(monkeypatch, 4)
    calls: list[int] = []

    def dies(*_a, **_k):
        calls.append(1)
        if len(calls) >= 3:
            raise ExtractorUnavailable("connection refused")
        return {"action": "keep", "dup_of": None, "rationale": "r"}

    monkeypatch.setattr(llm, "triage_extraction", dies)

    assert tail_steps.review_triaged_topup({}, lambda: None) == 2
    assert len(calls) == 4, "asked once more, then stopped"
    stop = {"reason": "model unavailable", "deferred": 4}
    assert consolidate._STOP_LOG == {"review_triaged_topup": stop}


# --- every row of a batch raises --------------------------------------------------


def _similar_is_broken(monkeypatch) -> None:
    def broken(*_a, **_k):
        raise RuntimeError("column does not exist")

    monkeypatch.setattr(review_triage.graph, "similar", broken)


def test_a_triage_whose_every_row_raises_is_a_failed_step(kb, monkeypatch, pushes):
    for n in range(review_triage.ALL_RAISED_MIN):
        _untriaged(f"bug{n}")
    _similar_is_broken(monkeypatch)

    counts = consolidate.main()

    assert counts["steps_failed"] == ["review_triaged"]
    ((lines, title, priority),) = pushes
    assert lines[0].startswith("ALERT: failed step(s): review_triaged (")
    assert not any(line.startswith("triaged:") for line in lines)
    assert (title, priority) == ("KB ALERT", "high")


def test_a_few_bad_rows_do_not_fail_the_batch(kb, monkeypatch):
    for n in range(review_triage.ALL_RAISED_MIN - 1):
        _untriaged(f"bad{n}")
    with monkeypatch.context() as patch:
        _similar_is_broken(patch)
        assert review_triage.run_triage(50) == 0, "too few to tell a bug from a bad row"

    bad = _untriaged("bad-last")
    good = _untriaged("good")
    answer = {"action": "keep", "dup_of": None, "rationale": "r"}

    def only_the_last(item, *_a, **_k):
        if item["title"] != "note good":
            raise RuntimeError("a bad row")
        return dict(answer)

    monkeypatch.setattr(llm, "triage_extraction", only_the_last)
    assert review_triage.run_triage(50) == 1, "a row got through, so the batch goes on"
    open_rows = [row["queue_id"] for row in review_triage.pending_triage(50)]
    assert bad in open_rows and good not in open_rows


def test_a_topup_that_fails_late_keeps_what_it_stored(kb, monkeypatch):
    """Rows that always raise stay at the head, so the last slice can hold nothing else."""
    for n in range(review_triage.ALL_RAISED_MIN):
        _untriaged(f"stuck{n}")
    _untriaged("good")
    _open_topup(monkeypatch, 4)

    def triage(item, *_a, **_k):
        if item["title"] != "note good":
            raise RuntimeError("a bad row")
        return {"action": "keep", "dup_of": None, "rationale": "r"}

    monkeypatch.setattr(llm, "triage_extraction", triage)
    counts: dict = {"review_triaged_topup": 0}
    run_report._run_step(
        counts,
        "review_triaged_topup",
        lambda: tail_steps.review_triaged_topup(counts, lambda: None),
    )

    assert counts["steps_failed"] == ["review_triaged_topup"]
    assert counts["review_triaged_topup"] == 1
    assert "topup triaged: 1" in digest.digest_lines(counts)


def test_a_failed_batch_leaves_no_stop_reason_to_the_topup(kb, monkeypatch):
    for n in range(review_triage.STOP_CHECK_EVERY + 1):
        _untriaged(f"cut{n}")
    _similar_is_broken(monkeypatch)
    answers = iter([None, "triage-share"])

    with pytest.raises(KBError, match="RuntimeError"):
        tail_steps.triage_step(50, lambda: next(answers))

    assert consolidate._STOP_LOG == {"review_triaged": {"reason": "triage-share", "deferred": 1}}
    assert triage_rest.take_stand_down() is None


# --- the search test --------------------------------------------------------------


def test_a_test_that_ran_is_not_called_missing_when_its_check_fails(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_eval_in_consolidation", True)
    monkeypatch.setattr(eval_harness, "load_golden", lambda golden_path=None: GOLDEN)
    monkeypatch.setattr(eval_harness, "evaluate", lambda *_a, **_k: ([], 0.98, 0.92))

    def broken(*_a, **_k):
        raise RuntimeError(f"comparison lost at {FAKE_QUESTION}")

    monkeypatch.setattr(eval_sentinel, "_detect_regression", broken)
    counts: dict = {}
    eval_sentinel.run_sentinel(counts)

    assert (counts["eval_status"], counts["eval_hit_at_5"]) == ("error", 0.98)
    assert digest_health_lines.health_alert_lines(counts) == [
        "ALERT: search test ran, but its check failed (RuntimeError)"
    ]
    now = datetime(2026, 12, 23, 6, tzinfo=PKT)
    nights = [_night(20, "ok"), (datetime(2026, 12, 21, 22, tzinfo=UTC), counts)]
    push = weekly_render._push_lines(now, nights, MISSES, [], 1, tz=PKT)
    assert [line for line in push if "search test" in line] == [
        "search test ran, but its check failed on 2026-12-21 (RuntimeError); trend: earlier nights"
    ]


def test_a_search_test_that_raises_is_named_by_its_class_only(kb, monkeypatch, pushes):
    monkeypatch.setattr(settings, "kb_eval_in_consolidation", True)
    monkeypatch.setattr(eval_harness, "load_golden", lambda golden_path=None: GOLDEN)

    def boom(*_a, **_k):
        raise ValueError(f"bad case: {FAKE_QUESTION}")

    monkeypatch.setattr(eval_harness, "evaluate", boom)

    counts = consolidate.main()

    ((lines, title, priority),) = pushes
    assert "ALERT: search test did not run (ValueError)" in lines
    assert (title, priority) == ("KB ALERT", "high")
    report = items.get_item(counts["report_item_id"])
    for text in ("\n".join(lines), report.body, str(report.meta)):
        assert FAKE_QUESTION not in text


@pytest.mark.parametrize("below", [True, False])
def test_a_search_test_below_its_floor_alerts_also_without_the_reranker(pushes, below):
    """No review row comes of such a night, so the push is the only place that says it."""
    counts = {
        "cohort_jobs_read": 0,
        "eval_status": "ok",
        "eval_hit_at_5": 0.41,
        "eval_mrr": 0.35,
        "eval_floor_hit_at_5": 0.75,
        "eval_floor_mrr": 0.5,
        "eval_rerank_tally": {"active": 60, "fallback": 1, "off": 0},
        "eval_regression": False,
        "eval_regression_measurement": {
            "rerank_fallback": 1,
            "hit_at_5": 0.41,
            "mrr": 0.35,
            "below_floor": below,
            "dropped": True,
            "cause": ["drop_hit_at_5"],
        },
    }
    line = (
        "ALERT: search test below its floor: hit@5 0.41 (floor 0.75), MRR 0.35 (floor 0.5); "
        "no reranker for 1 question(s)"
    )
    digest.push_run_digest(counts)
    ((lines, title, _priority),) = pushes
    assert (lines[0] == line, title) == (
        (True, "KB ALERT") if below else (False, "KB: the night was good")
    )
    assert lines.count(line) == below


def test_a_missing_test_file_is_news_only_where_the_test_ran_lately(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_eval_in_consolidation", True)
    monkeypatch.setattr(eval_harness, "load_golden", lambda golden_path=None: [])

    def lines() -> list[str]:
        counts: dict = {}
        eval_sentinel.run_sentinel(counts)
        assert counts["eval_status"] == "skipped"
        return digest_health_lines.health_alert_lines(counts)

    assert lines() == [], "a server that never had a test file"
    ran = ingest(
        "kb-system", "report", "r", "b", uri="report:x", meta={"eval_status": "ok"}, kind="chat"
    )
    assert lines() == ["ALERT: search test did not run (no test file)"]
    with db.transaction() as conn:
        conn.execute(
            "UPDATE items SET created_at = now() - interval '31 days' WHERE id = %s", (ran,)
        )
    assert lines() == [], "given up a month ago"


def _night(day: int, status: str | None, **meta) -> tuple[datetime, dict]:
    metrics = {"eval_hit_at_5": 1.0, "eval_mrr": 0.9} if status == "ok" else {}
    return datetime(2026, 12, day, 22, tzinfo=UTC), {"eval_status": status, **metrics, **meta}


@pytest.mark.parametrize(
    ("nights", "reason"),
    [
        ([_night(20, "ok"), _night(21, "error", eval_replay_error="KeyError")], "KeyError"),
        ([_night(20, "ok"), _night(21, "skipped")], "skipped"),
        ([_night(21, "skipped", eval_replay_missing=True)], "no test file"),
        ([_night(20, "error"), _night(21, "ok")], None),
        ([_night(20, "skipped"), _night(21, "skipped")], None),  # never had a test file
        ([_night(20, "ok"), _night(21, "ok"), _night(21, "error")], None),  # same night, it ran
        ([], None),
    ],
)
def test_the_weekly_says_when_the_newest_night_had_no_test(nights, reason):
    now = datetime(2026, 12, 23, 6, tzinfo=PKT)
    push = weekly_render._push_lines(now, nights, MISSES, [], 1, tz=PKT)
    said = [line for line in push if "search test" in line]
    if reason is None:
        assert said == []
        return
    night = "2026-12-21" if nights[-1][0].day == 21 else "?"
    assert said == [f"search test did not run on {night} ({reason}); trend: earlier nights"]
    assert push[push.index(said[0]) - 1].startswith("eval mrr: ")
    assert said[0].isascii()


# --- the 20-line cap --------------------------------------------------------------


def test_the_cap_cannot_cut_the_reason_for_small_counts():
    """The stopped line stood second to last, so a night with many optional facts lost it."""
    counts = {
        "queued_drained": 1,
        "queued_items_saved": 1,
        "review_triaged": 1,
        "auto_applied": 1,
        "contradiction_pairs_judged": 1,
        "groups_near_deferral_cap": 1,
        "drained_deferred": 1,
        "attempts_cap_retirements": 1,
        "attempts_cap_rows_retired": 1,
        "attempts_cap_names": {
            "attempts_cap_retirements": ["acme::session:12345"],
            "attempts_cap_rows_retired": ["acme::session:67890"],
        },
        "search_misses_24h": 12,
        "search_misses_thin_24h": 7,
        "untriaged_expiring_7d": 4,
        "capacity": {"pending_mb": 50},
        "models_left_out": ["small"],
        "wall_blocked_closed": 1,
        "review_triaged_topup": 1,
        "auto_apply_counts": {
            "triage_invalidated": 1,
            "triage_unresolvable": 1,
            "skipped_cluster_winner": 1,
        },
        "review_expired": 1,
        "never_triaged_open": 1,
        "auto_resolve_held": 1,
        "eval_rerank_tally": {"active": 1, "fallback": 0, "off": 0},
        "rerank_probe": "failed",
        "run_secs": 60.0,
        "stopped": {"summaries_written": {"reason": "deadline", "deferred": 4}},
    }
    lines = digest.digest_lines(counts)
    assert len(lines) == digest.DIGEST_MAX_LINES
    assert lines[0].startswith("ALERT: no answer")
    for name in ("acme::session:12345", "acme::session:67890"):
        assert "\n".join(lines).count(name) == 1 and name in "\n".join(lines[:3])
    assert lines[3] == "triage stuck (needs owner): 1"
    assert lines[4].startswith("EXPIRY:")
    assert lines[9] == "stopped early (deadline): summaries_written(4)"

    # Nor what is said once only: the test set is new, and its floors must be set again.
    counts["eval_epoch_reset"] = {"golden_hash": "e" * 12, "queries": 71, "skipped_epoch": 7}
    counts["eval_floor_hit_at_5"] = 0.97
    reminder = digest.digest_lines(counts)[10]
    assert reminder.startswith("eval epoch ") and "set the floors again" in reminder
