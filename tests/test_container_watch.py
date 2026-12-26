"""kb-worker's alarm for a container that Docker starts again and again."""

from __future__ import annotations

import subprocess

import pytest

from kbcore import notify
from kbworker import container_watch as watch

MINUTES = 60.0


@pytest.fixture(autouse=True)
def _fresh_worker(monkeypatch):
    monkeypatch.setattr(watch, "_seen", {})


@pytest.fixture()
def pushes(monkeypatch):
    sent: list[tuple[list[str], str, str]] = []

    def push(lines, *, title="KB nightly", priority="default"):
        sent.append((list(lines), title, priority))
        return True

    monkeypatch.setattr(notify, "push_digest", push)
    return sent


@pytest.fixture()
def counts(monkeypatch):
    now = {"kb-rest": 40, "kb-web": 0}  # an old loop, over before the worker started
    monkeypatch.setattr(watch, "restarts", lambda: dict(now))
    return now


def test_one_push_for_a_container_that_keeps_crashing(counts, pushes):
    assert watch.check(0) == []
    counts["kb-rest"] += 2
    assert watch.check(5 * MINUTES) == [] and pushes == []
    counts["kb-rest"] += 4
    assert watch.check(10 * MINUTES) == ["kb-rest"]
    ((lines, title, priority),) = pushes
    assert lines == [
        "ALERT: kb-rest keeps crashing: 6 times in an hour",
        "Why: docker logs --tail 50 kb-rest",
    ]
    assert (title, priority) == ("KB ALERT", "high")

    for minute in range(15, 200, 5):  # it goes on, and the owner knows
        counts["kb-rest"] += 5
        assert watch.check(minute * MINUTES) == []
    assert watch.check(300 * MINUTES) == []  # repaired
    counts["kb-rest"] += 3
    assert watch.check(305 * MINUTES) == ["kb-rest"], "a new loop is a new incident"
    assert len(pushes) == 2


def test_new_crashes_on_the_poll_that_forgets_the_old_ones(counts, pushes):
    watch.check(0)
    counts["kb-web"] += 3
    assert watch.check(5 * MINUTES) == ["kb-web"]
    for minute in range(10, 65, 5):
        assert watch.check(minute * MINUTES) == []
    counts["kb-web"] += 3
    assert watch.check(65 * MINUTES) == ["kb-web"]
    counts["kb-web"] += 3
    assert watch.check(70 * MINUTES) == []
    assert len(pushes) == 2


def test_slow_crashes_count_and_a_single_one_does_not(counts, pushes):
    assert watch.check(0) == []
    counts["kb-web"] = 1
    assert watch.check(5 * MINUTES) == [] and watch.check(70 * MINUTES) == []
    for minute in (75, 95, 115):
        counts["kb-web"] += 1
        told = watch.check(minute * MINUTES)
    assert told == ["kb-web"]


def test_a_deploy_and_a_stopped_container_are_no_crash(counts, pushes):
    assert watch.check(0) == []
    counts["kb-rest"] = 0  # made anew
    assert watch.check(5 * MINUTES) == []
    del counts["kb-web"]
    assert watch.check(10 * MINUTES) == []
    counts["kb-rest"] = 3
    assert watch.check(15 * MINUTES) == ["kb-rest"]


def test_a_push_that_failed_is_tried_again(counts, pushes, monkeypatch):
    watch.check(0)
    counts["kb-rest"] += 3
    delivered = notify.push_digest
    monkeypatch.setattr(notify, "push_digest", lambda *_a, **_k: False)
    assert watch.check(5 * MINUTES) == []
    monkeypatch.setattr(notify, "push_digest", delivered)
    assert watch.check(10 * MINUTES) == ["kb-rest"]


def test_what_docker_says_is_read(monkeypatch):
    asked = []

    def docker(*args):
        asked.append(args)
        return "a1\nb2\n" if args[0] == "ps" else "/kb-rest 7\n/kb-web 0\n"

    monkeypatch.setattr(watch, "_docker", docker)
    assert watch.restarts() == {"kb-rest": 7, "kb-web": 0}
    assert asked[0][-1] == "label=com.docker.compose.project=data-server"
    assert asked[1][-2:] == ("a1", "b2")
    monkeypatch.setattr(watch, "_docker", lambda *_a: "")
    assert watch.restarts() == {}


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("docker"),
        subprocess.CalledProcessError(1, "docker"),
        subprocess.TimeoutExpired("docker", 30),
    ],
)
def test_a_server_without_docker_goes_on(monkeypatch, pushes, error):
    def broken(*_args):
        raise error

    monkeypatch.setattr(watch, "_docker", broken)
    assert watch.check(0) == [] and pushes == []
