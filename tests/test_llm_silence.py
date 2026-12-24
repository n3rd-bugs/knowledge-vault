"""A model server that takes every request and answers none (kbcore.llm_silence).

Each request gets ten minutes, so without a limit across requests such a server holds the
nightly pass for up to 15 hours. Three in a row are the limit; a text that is too long for a
healthy model must not trip it. No network: httpx.post is scripted.
"""

from __future__ import annotations

import httpx
import pytest

from kbcore import ingest_queue, llm, llm_silence
from kbcore.config import settings
from kbcore.db import connect
from kbcore.errors import ExtractionFailed, ExtractorUnavailable
from kbworker import consolidate, digest_health_lines


class _Server:
    """Ollama, as far as these tests need it: what it does with a text, and with one word."""

    def __init__(self, monkeypatch, *, text: bool, word: bool) -> None:
        self.text, self.word = text, word
        self.asked: list[str] = []
        self.now = 1000.0
        monkeypatch.setattr(httpx, "post", self._post)
        monkeypatch.setattr(llm_silence.time, "monotonic", lambda: self.now)

    def _post(self, url, *, json, timeout):
        kind = "word" if json["options"].get("num_predict") == 1 else "text"
        self.asked.append(kind)
        if not getattr(self, kind):
            raise httpx.ReadTimeout("nothing came")
        reply = {"message": {"content": '{"items": []}'}, "done_reason": "stop"}
        return httpx.Response(200, json=reply, request=httpx.Request("POST", url))


def _read(text: str = "User: q\nAssistant: a") -> list:
    return llm.extract_items(text, model="m1")


def test_three_open_requests_are_the_limit(monkeypatch):
    server = _Server(monkeypatch, text=False, word=False)
    for _ in range(2):
        with pytest.raises(ExtractionFailed):  # so far it can be the text
            _read()
    with pytest.raises(ExtractorUnavailable):
        _read()
    assert server.asked == ["text", "text", "text", "word"]

    with pytest.raises(ExtractorUnavailable):
        _read()
    with pytest.raises(ExtractorUnavailable):
        llm.chat([{"role": "user", "content": "x"}], model="m2")
    assert len(server.asked) == 4, "nobody waits ten minutes again"


def test_texts_that_are_too_long_are_no_outage(monkeypatch):
    server = _Server(monkeypatch, text=False, word=True)
    for _ in range(7):
        with pytest.raises(ExtractionFailed):
            _read()
    assert server.asked.count("text") == 7
    assert server.asked.count("word") == 2, "asked after every third one"
    assert not llm_silence.is_silent()


def test_one_answer_starts_the_count_again(monkeypatch):
    server = _Server(monkeypatch, text=False, word=False)
    for answers in (False, False, True, False, False):
        server.text = answers
        if answers:
            assert _read() == []
        else:
            with pytest.raises(ExtractionFailed):
                _read()
    assert "word" not in server.asked


def test_after_a_rest_the_word_is_asked_first(monkeypatch):
    server = _Server(monkeypatch, text=False, word=False)
    for _ in range(3):
        with pytest.raises((ExtractionFailed, ExtractorUnavailable)):
            _read()
    server.asked.clear()

    server.now += llm_silence.REST_SECONDS + 1
    with pytest.raises(ExtractorUnavailable):
        _read()
    assert server.asked == ["word"], "no text waits for a server that is still away"

    server.now += llm_silence.REST_SECONDS + 1
    server.text = server.word = True
    assert _read() == []
    assert server.asked == ["word", "word", "text"]


def test_only_the_reading_of_the_queue_waits_for_a_server(monkeypatch):
    """A question of deep search, or of a step after the reading, fails at once."""

    def refuse(url, **_kw):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", refuse)
    monkeypatch.setattr(llm_silence.time, "sleep", lambda _s: pytest.fail("it waits"))
    for _ in range(4):
        with pytest.raises(ExtractorUnavailable):
            llm.chat([{"role": "user", "content": "x"}], model="m2")
    assert not llm_silence.is_silent(), "the next one may find it back"


@pytest.fixture
def _always_open(monkeypatch):
    monkeypatch.setattr(settings, "kb_drain_deadline", "")
    monkeypatch.setattr(settings, "kb_drain_deadline_days", "")
    monkeypatch.setattr(settings, "kb_power_db", "")
    monkeypatch.setattr(settings, "kb_drain_cohort", 4)
    monkeypatch.setattr(settings, "kb_extract_ensemble", "m1,m2,m3")
    monkeypatch.setattr(settings, "kb_ensemble_shadow", False)
    consolidate.reset_stop_cache()
    consolidate._STOP_LOG.clear()
    yield
    consolidate.reset_stop_cache()
    consolidate._STOP_LOG.clear()


def test_the_drain_stops_for_the_night_and_burns_no_try(kb, monkeypatch, _always_open):
    for n in range(12):
        ingest_queue.enqueue(f"p{n:02}", f"User: q{n}\nAssistant: a{n}", kind="session")
    server = _Server(monkeypatch, text=False, word=False)

    assert consolidate._drain_ingest_queue() == (0, 0)

    assert server.asked == ["text", "text", "text", "word"], "33 minutes, not 6 hours"
    with connect() as conn:
        rows = conn.execute(
            "SELECT status, attempts, deferrals, count(*) FROM ingest_queue GROUP BY 1, 2, 3 "
            "ORDER BY 3"
        ).fetchall()
    assert rows == [("pending", 0, 0, 8), ("pending", 0, 1, 4)], "only the first cohort was tried"
    stop = consolidate._STOP_LOG["queued_drained"]
    assert stop == {"reason": "model unavailable", "deferred": 12}
    counts = {"stopped": dict(consolidate._STOP_LOG), **consolidate._COHORT_STATS}
    assert "ALERT: a model did not answer: 4 window(s) not read" in (
        digest_health_lines.health_alert_lines(counts)
    )
