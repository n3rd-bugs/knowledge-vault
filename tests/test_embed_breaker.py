"""The remote embed host is a PREFERENCE, never a dependency — and a dead one
must not be re-probed on every call.

Measured 2026-07-29: with the RTX box asleep, a drain paid the 10s connect
timeout on all 73 embed calls (12 minutes) while the GPU sat at 0%, because the
process was blocked on a socket rather than computing.
"""

from __future__ import annotations

import httpx
import pytest

from kbcore import embed
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable, ExtractionFailed

# conftest autouse-mocks embed.embed_texts for every test (mock only Ollama).
# This suite is ABOUT that function's host selection, so it needs the real one —
# captured at import, before the fixture swaps it out.
_REAL_EMBED_TEXTS = embed.embed_texts

REMOTE = "http://10.0.0.254:11434"
LOCAL = "http://127.0.0.1:11434"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    embed.reset_host_health()
    monkeypatch.setattr(embed, "embed_texts", _REAL_EMBED_TEXTS)
    monkeypatch.setattr(settings, "kb_embed_url", REMOTE)
    monkeypatch.setattr(settings, "ollama_url", LOCAL)
    yield
    embed.reset_host_health()


def _install(monkeypatch, dead: set[str]) -> list[str]:
    """Record every host actually dialled; hosts in `dead` time out."""
    tried: list[str] = []

    def fake_post(url, **kw):
        host = url.rsplit("/api/", 1)[0]
        tried.append(host)
        if host in dead:
            raise httpx.ConnectTimeout("box is asleep")
        return httpx.Response(
            200,
            json={"embeddings": [[0.1] * settings.kb_embed_dim]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    return tried


def test_a_dead_remote_is_dialled_once_then_skipped(monkeypatch):
    """The whole point: the second call must not pay the timeout again."""
    tried = _install(monkeypatch, dead={REMOTE})

    for _ in range(5):
        _REAL_EMBED_TEXTS(["x"])

    assert tried.count(REMOTE) == 1, f"dead host re-probed {tried.count(REMOTE)}x"
    assert tried.count(LOCAL) == 5, "the fallback did not serve every call"


def test_the_breaker_reopens_so_a_returning_box_is_picked_up(monkeypatch):
    """A cooldown that never expires would strand the remote after it comes back."""
    tried = _install(monkeypatch, dead={REMOTE})
    _REAL_EMBED_TEXTS(["x"])
    assert tried.count(REMOTE) == 1

    monkeypatch.setattr(embed, "_HOST_DOWN_SECONDS", 0.0)
    embed._mark_down(REMOTE)  # re-trip with the zero cooldown
    _REAL_EMBED_TEXTS(["x"])
    assert tried.count(REMOTE) == 2, "the breaker never re-probed"


def test_a_recovered_host_is_used_again_and_the_breaker_clears(monkeypatch):
    dead: set[str] = {REMOTE}
    tried = _install(monkeypatch, dead=dead)
    _REAL_EMBED_TEXTS(["x"])

    dead.clear()  # the box comes back
    embed.reset_host_health()  # cooldown elapses
    _REAL_EMBED_TEXTS(["x"])

    assert tried[-1] == REMOTE, "the recovered host was not preferred again"
    assert not embed._is_down(REMOTE), "the breaker stayed open after a success"


def test_the_last_host_is_never_skipped(monkeypatch):
    """Skipping the fallback of last resort would fail the call outright rather
    than serving it slowly — the breaker must never cause an outage."""
    tried = _install(monkeypatch, dead=set())
    embed._mark_down(LOCAL)
    embed._mark_down(REMOTE)

    _REAL_EMBED_TEXTS(["x"])
    assert LOCAL in tried, "the only remaining host was skipped"


# --- queries: their own limits and their own memory of a dead host ---------------


class _Clock:
    """embed.py's clock, moved by hand: no test here waits."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture()
def clock(monkeypatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(embed, "time", c)
    return c


def _install_failing(monkeypatch, clock: _Clock, fails: dict[str, type]) -> list[tuple]:
    """Record (host, timeout) per dial. A host in ``fails`` raises that error after the
    whole time its limit allows, as a real one does."""
    dials: list[tuple] = []

    def fake_post(url, *, timeout, **kw):
        host = url.rsplit("/api/", 1)[0]
        dials.append((host, timeout))
        if host in fails:
            clock.now += timeout.connect
            if fails[host] is httpx.ReadTimeout:
                clock.now += timeout.read
            raise fails[host]("no answer")
        vec = [0.1] * settings.kb_embed_dim
        return httpx.Response(200, json={"embeddings": [vec]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    return dials


def test_a_query_leaves_a_host_it_cannot_connect_to_out_for_15_minutes(monkeypatch, clock):
    dials = _install_failing(monkeypatch, clock, {REMOTE: httpx.ConnectTimeout})
    start = clock.now

    embed.embed_query("first")
    assert clock.now - start == 1.5, "a dead host costs a query its connect limit, no more"
    clock.now = start + 850
    embed.embed_query("a prompt 14 minutes later")
    assert [h for h, _ in dials] == [REMOTE, LOCAL, LOCAL]

    clock.now = start + 910
    embed.embed_query("after 15 minutes the host gets another chance")
    assert [h for h, _ in dials][3:] == [REMOTE, LOCAL]


def test_a_query_that_waited_for_an_answer_leaves_the_host_out_for_90_s(monkeypatch, clock):
    """It did connect, so the machine is there and may answer the next one."""
    dials = _install_failing(monkeypatch, clock, {REMOTE: httpx.ReadTimeout})
    embed.embed_query("first")
    clock.now += 95
    embed.embed_query("second")
    assert [h for h, _ in dials] == [REMOTE, LOCAL, REMOTE, LOCAL]


def test_a_querys_mark_does_not_take_the_host_from_the_drain(monkeypatch, clock):
    """And the drain keeps its own limits and its own 90 s."""
    dials = _install_failing(monkeypatch, clock, {REMOTE: httpx.ConnectTimeout})
    embed.embed_query("a query fails first")
    dials.clear()

    _REAL_EMBED_TEXTS(["a chunk"])
    assert dials == [(REMOTE, embed._TIMEOUT), (LOCAL, embed._TIMEOUT)]
    clock.now += 95
    dials.clear()
    _REAL_EMBED_TEXTS(["a later chunk"])
    assert [h for h, _ in dials] == [REMOTE, LOCAL], "the drain re-probes after 90 s"


def test_a_drain_call_that_gets_through_clears_the_querys_mark(monkeypatch, clock):
    fails = {REMOTE: httpx.ConnectTimeout}
    dials = _install_failing(monkeypatch, clock, fails)
    embed.embed_query("the box is asleep")
    fails.clear()  # it comes back, and the drain finds it first
    _REAL_EMBED_TEXTS(["a chunk"])
    dials.clear()

    embed.embed_query("well inside the 15 minutes")
    assert [h for h, _ in dials] == [REMOTE]


def test_two_hosts_that_never_answer_cost_a_query_less_than_20_s(monkeypatch, clock):
    """The search at session start gives up on everything after 20 s, reranker included."""
    hung = httpx.ReadTimeout
    dials = _install_failing(monkeypatch, clock, {REMOTE: hung, LOCAL: hung})
    start = clock.now
    with pytest.raises(EmbedderUnavailable):
        embed.embed_query("nobody answers")

    assert clock.now - start <= 18
    assert dials[0][1].read == 11.0, "enough for a cold model load of 9 s"
    assert dials[1][1].read >= 4, "a warm fallback still has time to answer"


def _bad_remote(monkeypatch, status: int, text: str) -> list[str]:
    """The remote host answers every call with this error; the local one works."""
    dials: list[str] = []

    def fake_post(url, **_k):
        host = url.rsplit("/api/", 1)[0]
        dials.append(host)
        request = httpx.Request("POST", url)
        if host == REMOTE:
            return httpx.Response(status, text=text, request=request)
        vec = [0.1] * settings.kb_embed_dim
        return httpx.Response(200, json={"embeddings": [vec]}, request=request)

    monkeypatch.setattr(httpx, "post", fake_post)
    return dials


@pytest.mark.parametrize("status", [404, 500, 503])
def test_a_query_goes_on_to_the_next_host_when_one_answers_badly(monkeypatch, clock, status):
    """The other PC is on and gaming: "model requires more system memory". The local host is
    idle, so the query must not end without vectors. The drain keeps stopping there."""
    dials = _bad_remote(monkeypatch, status, "model requires more system memory")
    assert embed.embed_query("the remote has no memory left")
    assert dials == [REMOTE, LOCAL]
    dials.clear()
    embed.embed_query("the next one does not ask it again for 90 s")
    assert dials == [LOCAL]
    embed.reset_host_health()
    with pytest.raises(EmbedderUnavailable):
        _REAL_EMBED_TEXTS(["a chunk"])


def test_a_query_that_is_rejected_for_its_text_is_not_asked_twice(monkeypatch, clock):
    dials = _bad_remote(monkeypatch, 400, "input too long")
    with pytest.raises(ExtractionFailed):
        embed.embed_query("x" * 100)
    assert dials == [REMOTE]


@pytest.mark.parametrize("local", [httpx.ReadTimeout, httpx.ConnectError])
def test_queries_do_not_wait_again_for_hosts_that_just_failed(monkeypatch, clock, local):
    """The remote is off and the local model slot is busy: without this, every prompt of every
    session waits 15 s for the last host before its text matches come."""
    dials = _install_failing(monkeypatch, clock, {REMOTE: httpx.ConnectTimeout, LOCAL: local})
    with pytest.raises(EmbedderUnavailable):
        embed.embed_query("the first prompt pays")
    dials.clear()

    clock.now += 20
    before = clock.now
    with pytest.raises(EmbedderUnavailable):
        embed.embed_query("the next one")
    assert dials == [] and clock.now == before

    clock.now += 75  # 95 s after the failure
    with pytest.raises(EmbedderUnavailable):
        embed.embed_query("and the last host gets its next chance after 90 s, never 15 minutes")
    assert [h for h, _ in dials] == [LOCAL]


def test_the_drain_still_asks_the_last_host_while_queries_leave_it_out(monkeypatch, clock):
    fails = {REMOTE: httpx.ConnectTimeout, LOCAL: httpx.ReadTimeout}
    dials = _install_failing(monkeypatch, clock, fails)
    with pytest.raises(EmbedderUnavailable):
        embed.embed_query("nobody answers")
    del fails[LOCAL]
    _REAL_EMBED_TEXTS(["a chunk"])
    dials.clear()

    embed.embed_query("the drain got through, so queries may ask again")
    assert [h for h, _ in dials] == [LOCAL]


def test_the_nightly_measurements_keep_their_patience(monkeypatch, clock):
    """One failed query ends the measurement of a night, and nobody waits for it: the search
    test and the fingerprint ask the last host whatever a query found, and give each host
    time for a cold model load."""
    fails = {REMOTE: httpx.ReadTimeout, LOCAL: httpx.ReadTimeout}
    dials = _install_failing(monkeypatch, clock, fails)
    with pytest.raises(EmbedderUnavailable):
        embed.embed_query("a prompt just failed on both")
    del fails[LOCAL]
    dials.clear()

    embed.query_fingerprint()
    assert dials == [(REMOTE, embed._PATIENT_TIMEOUT), (LOCAL, embed._PATIENT_TIMEOUT)]
    assert embed._PATIENT_TIMEOUT.read == 30.0
