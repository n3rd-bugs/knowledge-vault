"""kb-worker's alarm for a night that sent nothing: one push per missing report."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from kbcore import consolidation, db, notify
from kbcore.config import settings
from kbcore.ingest import ingest
from kbworker import container_watch, silence_watch, watcher

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh_worker(monkeypatch):
    monkeypatch.setattr(silence_watch, "_told", None)
    monkeypatch.setattr(settings, "kb_silence_alert_hours", 48)


@pytest.fixture()
def pushes(monkeypatch):
    sent: list[tuple[list[str], str, str]] = []

    def push(lines, *, title="KB nightly", priority="default", unanswered=False):
        sent.append((list(lines), title, priority))
        return True

    monkeypatch.setattr(notify, "push_digest", push)
    return sent


def _report(age_hours: float) -> None:
    uri = f"report:{age_hours}"
    item = ingest("kb-system", "report", uri, uri, uri=uri, meta={"consolidation": True})
    with db.transaction() as conn:
        conn.execute(
            "UPDATE items SET created_at = %s WHERE id = %s",
            (NOW - timedelta(hours=age_hours), item),
        )


def _restart(monkeypatch) -> None:
    monkeypatch.setattr(silence_watch, "_told", None)


def test_one_push_per_missing_report_across_restarts(kb, monkeypatch, pushes):
    _report(49)

    assert silence_watch.check(NOW) is True
    ((lines, title, priority),) = pushes
    assert lines[0].startswith("ALERT: no nightly report since 2026-12-2")
    assert lines[0].endswith("(49 h)") and all(line.isascii() for line in lines)
    assert (title, priority) == ("KB ALERT", "high")

    assert silence_watch.check(NOW + timedelta(hours=5)) is False
    _restart(monkeypatch)
    assert silence_watch.check(NOW + timedelta(hours=30)) is False, "the marker outlives a restart"
    assert len(pushes) == 1

    _report(-1)  # a pass finished: that incident is over, and a new silence is a new one
    assert silence_watch.check(NOW + timedelta(hours=40)) is False
    assert silence_watch.check(NOW + timedelta(hours=60)) is True
    assert len(pushes) == 2


def test_a_normal_weekend_and_a_new_server_stay_silent(kb, pushes):
    assert silence_watch.check(NOW) is False, "no report ever: nothing to miss"
    _report(38)
    assert silence_watch.check(NOW) is False
    assert pushes == []


def test_a_weekend_pass_may_take_two_days(kb, monkeypatch, pushes):
    """Friday noon to Sunday night without a report is one long pass, not a missing one."""
    friday = datetime(2026, 12, 18, 12, 0).astimezone()  # noqa: DTZ001 — local, as the rule is
    monkeypatch.setattr(consolidation, "last_consolidation_at", lambda: friday)
    assert silence_watch.check(friday + timedelta(hours=60)) is False
    assert silence_watch.check(friday + timedelta(hours=71)) is False
    assert silence_watch.check(friday + timedelta(hours=73)) is True
    monday = friday + timedelta(days=3)
    monkeypatch.setattr(consolidation, "last_consolidation_at", lambda: monday)
    assert silence_watch.check(monday + timedelta(hours=49)) is True, "a workday gets no extra day"


def test_zero_switches_it_off(kb, monkeypatch, pushes):
    _report(500)
    monkeypatch.setattr(settings, "kb_silence_alert_hours", 0)
    assert silence_watch.check(NOW) is False and pushes == []


def test_a_database_that_is_down_is_no_alarm_and_no_crash(monkeypatch, pushes):
    def down():
        raise OSError("connection refused")

    monkeypatch.setattr(consolidation, "last_consolidation_at", down)
    assert silence_watch.check(NOW) is False and pushes == []


def test_a_push_that_failed_is_tried_again(kb, monkeypatch, pushes):
    _report(49)
    delivered = notify.push_digest
    monkeypatch.setattr(notify, "push_digest", lambda *_a, **_k: False)
    assert silence_watch.check(NOW) is False
    monkeypatch.setattr(notify, "push_digest", delivered)
    assert silence_watch.check(NOW) is True


@pytest.fixture()
def server(monkeypatch):
    """The push server: what reached it, and how it answers. The last answer stays."""
    monkeypatch.setattr(settings, "kb_notify_url", "https://push.example.com")
    monkeypatch.setattr(settings, "kb_notify_topic", "t")
    seen = SimpleNamespace(asked=0, answers=[])

    def post(url, **_how):
        seen.asked += 1
        answer = seen.answers.pop(0) if len(seen.answers) > 1 else seen.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(notify.httpx, "post", post)
    return seen


def _six_hours() -> list[bool]:
    step = timedelta(seconds=silence_watch.CHECK_INTERVAL)
    return [silence_watch.check(NOW + n * step) for n in range(36)]


def test_a_server_that_answers_too_late_gets_the_push_once(kb, monkeypatch, server):
    """The message had arrived every time: 36 in six hours."""
    _report(49)
    server.answers = [httpx.ReadTimeout("no answer in 8 s")]
    assert _six_hours() == [True] + [False] * 35
    _restart(monkeypatch)
    assert silence_watch.check(NOW + timedelta(hours=7)) is False
    assert server.asked == 1


def test_a_push_that_cannot_have_arrived_is_sent_until_one_does(kb, server):
    _report(49)
    server.answers = [
        403,
        429,
        503,
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("no line"),
        httpx.WriteTimeout("half sent"),
        200,
    ]
    assert _six_hours() == [False] * 6 + [True] + [False] * 29
    assert server.asked == 7


def test_a_state_folder_that_cannot_be_written_does_not_repeat_the_push(
    kb, monkeypatch, pushes, tmp_path
):
    _report(49)
    blocked = tmp_path / "a-file"
    blocked.write_text("")
    monkeypatch.setattr(settings, "kb_state_dir", blocked)
    assert silence_watch.check(NOW) is True
    assert silence_watch.check(NOW) is False
    assert len(pushes) == 1


def test_an_unreadable_marker_counts_as_not_told(kb, pushes):
    _report(49)
    marker = silence_watch._marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{half")
    assert silence_watch.check(NOW) is True
    told = json.loads(marker.read_text())["report_at"]
    assert datetime.fromisoformat(told) == NOW - timedelta(hours=49)


def test_the_worker_loop_looks_every_few_minutes_not_on_every_tick(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "kb_inbox", tmp_path / "inbox")
    for step in ("_drain_consolidation_requests", "_drain_deep_search_jobs", "_run_reposcan"):
        monkeypatch.setattr(watcher, step, lambda: None)
    clock = {"now": 1000.0, "ticks": 0}
    looks: list[float] = []

    class _Time:
        monotonic = staticmethod(lambda: clock["now"])

        @staticmethod
        def sleep(seconds):
            clock["now"] += seconds
            clock["ticks"] += 1
            if clock["ticks"] == 25:  # 12.5 minutes
                raise KeyboardInterrupt

    monkeypatch.setattr(watcher, "time", _Time)
    monkeypatch.setattr(silence_watch, "check", lambda: looks.append(clock["now"]))
    containers: list[float] = []
    monkeypatch.setattr(container_watch, "check", containers.append)

    watcher.main()

    assert looks == [1000.0, 1000.0 + silence_watch.CHECK_INTERVAL]
    assert containers == [1000.0 + n * container_watch.CHECK_INTERVAL for n in range(3)]
