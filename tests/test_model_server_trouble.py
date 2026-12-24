"""What the reading of the queue does when the model server makes trouble (kbcore.llm_silence).

One extra model that hangs is left out, a server that is away is waited for, and one that
answers nobody ends the reading. The queue is the real one in the test database; only the
requests to the server and the clock are replaced.
"""

from __future__ import annotations

import json as js

import httpx
import pytest

from kbcore import ingest_queue, items, llm, llm_silence, notify
from kbcore.config import settings
from kbcore.db import connect
from kbcore.errors import ExtractorUnavailable
from kbworker import consolidate, digest_health_lines

SESSIONS = 12  # of one window each, in three cohorts of four
FOREVER = 1e9


class _Server:
    """Ollama and the clock. m1 is the primary model, m2 also the second judge.

    Each model finds a note of its own in each session, so a cohort is 24 requests: 4 texts for
    each model, 4 notes for the second judge and 8 for the primary one.
    """

    def __init__(self, monkeypatch) -> None:
        self.now = 1000.0
        self.slept = 0.0
        self.hangs: set[str] = set()
        self.breaks: dict[int, float] = {}  # request number -> how long nobody is there then
        self.kills = lambda model, text: False  # a request that takes the server down
        self.back_at = 0.0
        self.asked: list[tuple[str, str]] = []
        monkeypatch.setattr(httpx, "post", self._post)
        monkeypatch.setattr(httpx, "get", self._get)
        monkeypatch.setattr(llm_silence.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(llm_silence.time, "sleep", self._sleep)

    def _sleep(self, seconds: float) -> None:
        self.now += seconds
        self.slept += seconds

    def _connect(self) -> None:
        if self.now < self.back_at:
            raise httpx.ConnectError("[Errno 111] Connection refused")

    def _get(self, url, *, timeout):
        assert url.endswith("/api/version"), "nothing that costs the server work"
        self._connect()
        return httpx.Response(200, json={"version": "0"}, request=httpx.Request("GET", url))

    def _post(self, url, *, json, timeout):
        self._connect()
        model, text = json["model"], json["messages"][-1]["content"]
        kind = "text"
        if json["options"].get("num_predict") == 1:
            kind = "word"
        elif "supported" in json["messages"][0]["content"]:
            kind = "judge"
        self.asked.append((model, kind))
        if model in self.hangs:
            self.now += timeout.read
            raise httpx.ReadTimeout("nothing came")
        self.now += 1 if kind == "word" else 40
        away = self.breaks.pop(len(self.asked), 8.0 if self.kills(model, text) else None)
        if away:
            self.back_at = self.now + away
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        said = next((ln[6:] for ln in text.splitlines() if ln.startswith("User: ")), "")
        note = {"type": "note", "title": f"{model} heard {said}", "body": f"{model}: {said}"}
        reply = {"supported": True} if kind == "judge" else {"items": [{**note, "quote": said}]}
        body = {"message": {"content": js.dumps(reply)}, "done_reason": "stop"}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    def asked_of(self, model: str) -> list[str]:
        return [kind for name, kind in self.asked if name == model]


@pytest.fixture
def server(kb, monkeypatch):
    for name, value in {
        "kb_drain_deadline": "",
        "kb_drain_deadline_days": "",
        "kb_power_db": "",
        "kb_drain_cohort": 4,
        "kb_extract_model": "m1",
        "kb_extract_ensemble": "m2,m3",
        "kb_ensemble_shadow": False,
        "kb_ensemble_secondary_judge": "m2",
    }.items():
        monkeypatch.setattr(settings, name, value)
    for n in range(SESSIONS):
        _enqueue(n)
    consolidate.reset_stop_cache()
    consolidate._STOP_LOG.clear()
    yield _Server(monkeypatch)
    consolidate.reset_stop_cache()
    consolidate._STOP_LOG.clear()


def _enqueue(n: int) -> None:
    said = f"User: pump {n} stops at 30 volts\nAssistant: noted"
    assert ingest_queue.enqueue(f"p{n:02}", said, kind="session").id


def _read() -> dict:
    """Read the queue once; the counts are what the push is made of."""
    _rows_read, saved = consolidate._drain_ingest_queue()
    stopped = dict(consolidate._STOP_LOG)
    return {**consolidate._COHORT_STATS, "queued_items_saved": saved, "stopped": stopped}


def _rows() -> list[tuple]:
    """``(status, attempts, deferrals, how many)`` of the queue."""
    with connect() as conn:
        return conn.execute(
            "SELECT status, attempts, deferrals, count(*) FROM ingest_queue "
            "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"
        ).fetchall()


ALL_READ = [("extracted", 0, 0, SESSIONS)]


def test_a_night_without_trouble(server):
    counts = _read()
    assert _rows() == ALL_READ
    assert counts["queued_items_saved"] == 3 * SESSIONS
    assert (len(server.asked), server.slept) == (3 * 24, 0)
    assert digest_health_lines.health_alert_lines(counts) == []


# --- one model hangs ----------------------------------------------------------------


@pytest.mark.parametrize("hangs", [["m2"], ["m3"], ["m2", "m3"]], ids="+".join)
def test_an_extra_model_that_hangs_is_left_out(server, hangs):
    server.hangs = set(hangs)
    counts = _read()
    assert _rows() == ALL_READ
    assert counts["queued_items_saved"] == (3 - len(hangs)) * SESSIONS
    for model in hangs:
        assert server.asked_of(model) == ["text"] * 3 + ["word"], "and not again, not to judge"
    assert digest_health_lines.health_alert_lines(counts) == [
        f"ALERT: no answer from {', '.join(hangs)} (the queue was read with the other models)"
    ]


def test_the_push_and_the_report_of_the_night_name_it(server, monkeypatch):
    monkeypatch.setattr(settings, "kb_review_triage_batch", 0)
    monkeypatch.setattr(settings, "kb_contradiction_pair_cap", 0)
    sent = []
    monkeypatch.setattr(notify, "push_digest", lambda lines, **how: sent.append((lines, how)) or 1)
    server.hangs = {"m2"}
    counts = consolidate.main()
    ((lines, how),) = sent
    assert "ALERT: no answer from m2 (the queue was read with the other models)" in lines
    assert how["title"] == "KB ALERT"
    report = items.get_item(counts["report_item_id"])
    assert report.meta["models_left_out"] == ["m2"]
    assert "m2" not in report.body, "the body is search vocabulary"


def test_the_next_reading_asks_it_again(server):
    server.hangs = {"m2"}
    _read()
    server.hangs = set()
    server.asked.clear()
    _enqueue(SESSIONS)
    counts = _read()
    assert server.asked_of("m2") == ["text", "judge"]
    assert digest_health_lines.health_alert_lines(counts) == []


@pytest.mark.parametrize(
    ("answered", "words"), [(0, ["m1"]), (29, ["m2", "m1"])], ids=["primary first", "extra first"]
)
def test_a_server_that_answers_nobody_ends_the_reading(server, monkeypatch, answered, words):
    whole = server._post

    def post(url, *, json, timeout):
        if len(server.asked) >= answered:
            server.hangs = {"m1", "m2", "m3"}
        return whole(url, json=json, timeout=timeout)

    monkeypatch.setattr(httpx, "post", post)
    counts = _read()
    assert [model for model, kind in server.asked if kind == "word"] == words
    assert len(server.asked) == answered + 3 + len(words), "then nobody is asked any more"
    done = 4 * (answered // 24)
    read = [("extracted", 0, 0, done)] if done else []
    assert _rows() == [*read, ("pending", 0, 0, 8 - done), ("pending", 0, 1, 4)]
    assert counts["stopped"]["queued_drained"]["reason"] == "model unavailable"
    assert digest_health_lines.health_alert_lines(counts) == [
        "ALERT: a model did not answer: 4 window(s) not read"
    ]


# --- the server is away -------------------------------------------------------------


@pytest.mark.parametrize(
    "request_no",
    [1, 26, 31, 38, 45],
    ids=["the first one", "primary", "extra", "second judge", "judge"],
)
def test_a_server_that_comes_back_is_waited_for(server, request_no):
    server.breaks = {request_no: 60}
    counts = _read()
    assert _rows() == ALL_READ, "nothing put off, no try lost"
    assert counts["queued_items_saved"] == 3 * SESSIONS
    assert len(server.asked) == 3 * 24 + 1, "only the request that broke off is sent again"
    assert 60 <= server.slept <= 65
    assert digest_health_lines.health_alert_lines(counts) == []


def test_it_is_waited_for_with_a_single_model_too(server, monkeypatch):
    monkeypatch.setattr(settings, "kb_extract_ensemble", "")
    server.breaks = {3: 60}
    counts = _read()
    assert _rows() == ALL_READ
    assert counts["queued_items_saved"] == SESSIONS


@pytest.mark.parametrize("cohort", [4, 1], ids=["by cohort", "one at a time"])
def test_no_transaction_is_open_while_it_waits(server, monkeypatch, cohort):
    monkeypatch.setattr(settings, "kb_drain_cohort", cohort)
    in_transaction = []

    def sleep(seconds: float) -> None:
        with connect() as conn:
            (others,) = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND state LIKE 'idle in transaction%'"
            ).fetchone()
        in_transaction.append(others)
        server._sleep(seconds)

    monkeypatch.setattr(llm_silence.time, "sleep", sleep)
    server.breaks = dict.fromkeys(range(2, 32, 3), 10)  # under every kind of request
    _read()
    assert _rows() == ALL_READ
    assert len(in_transaction) >= 20 and not any(in_transaction)


@pytest.mark.parametrize(
    ("cohort", "request_no"), [(4, 26), (1, 7)], ids=["by cohort", "one at a time"]
)
def test_a_server_that_stays_away_puts_off_one_cohort_only(server, monkeypatch, cohort, request_no):
    monkeypatch.setattr(settings, "kb_drain_cohort", cohort)
    server.breaks = {request_no: FOREVER}
    counts = _read()
    assert _rows() == [
        ("extracted", 0, 0, cohort),
        ("pending", 0, 0, SESSIONS - 2 * cohort),
        ("pending", 0, 1, cohort),
    ]
    assert server.slept == llm_silence.WAIT_SECONDS == 600
    assert counts["stopped"]["queued_drained"]["reason"] == "model unavailable"
    assert digest_health_lines.health_alert_lines(counts) == [
        f"ALERT: a model did not answer: {cohort} window(s) not read"
    ]


def test_after_the_reading_nobody_waits(server):
    """The later steps of the pass, and deep search in the same process, fail at once."""
    _read()
    server.back_at = FOREVER
    with pytest.raises(ExtractorUnavailable):
        llm.chat([{"role": "user", "content": "x"}])
    assert server.slept == 0


def test_the_ten_minutes_are_for_the_whole_reading(server):
    server.breaks = {26: 400, 50: 400}
    _read()
    assert _rows() == [("extracted", 0, 0, 8), ("pending", 0, 1, 4)]
    assert server.slept == 600


def test_the_end_of_the_pass_ends_the_wait(server, monkeypatch):
    monkeypatch.setattr(
        consolidate, "should_stop", lambda: "deadline" if server.slept >= 20 else None
    )
    server.breaks = {26: FOREVER}
    counts = _read()
    assert server.slept == 20
    assert _rows() == [("extracted", 0, 0, 4), ("pending", 0, 0, 4), ("pending", 0, 1, 4)]
    assert counts["stopped"]["queued_drained"]["reason"] == "deadline"


def test_an_extra_model_that_takes_the_server_down_is_left_out(server):
    server.kills = lambda model, text: model == "m3"
    counts = _read()
    assert _rows() == ALL_READ
    assert counts["queued_items_saved"] == 2 * SESSIONS
    assert server.slept <= 100
    assert digest_health_lines.health_alert_lines(counts) == [
        "ALERT: no answer from m3 (the queue was read with the other models)"
    ]


def test_a_text_that_takes_the_server_down_costs_only_its_own_session(server):
    server.kills = lambda model, text: model == "m1" and text.startswith("User: pump 5 ")
    counts = _read()
    assert _rows() == [("extracted", 0, 0, 11), ("failed", 1, 0, 1)], "to be tried again"
    assert counts["queued_items_saved"] == 3 * 11
    assert digest_health_lines.health_alert_lines(counts) == []
