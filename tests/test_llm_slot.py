"""One model on the card: a request that waits tells the loaded one to go (kbcore.llm_slot)."""

from __future__ import annotations

import threading
import time

import httpx
import pytest

from kbcore import embed, llm, llm_slot
from kbcore.config import settings

OLD, NEW = "old:12b", "new:14b"
EMBED = embed.embed_texts  # the real one: conftest puts another in its place for every test


class _Ollama:
    """One slot. A request for a model that is not on the card waits until the other one goes,
    and nobody but the ``generate`` with no time to stay sends that away."""

    def __init__(self, monkeypatch, loaded: list[str]) -> None:
        self.loaded, self.asked, self.deaf = loaded, [], 0
        self.gone = threading.Event()
        monkeypatch.setattr(httpx, "get", self._get)
        monkeypatch.setattr(httpx, "post", self._post)
        monkeypatch.setattr(llm_slot, "EVERY", 0.05)

    def _reply(self, url: str, body: dict) -> httpx.Response:
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    def _get(self, url, *, timeout):
        return self._reply(url, {"models": [{"name": name} for name in self.loaded]})

    def _post(self, url, *, json, timeout):
        what = url.rpartition("/")[2]
        self.asked.append((what, json["model"], json["keep_alive"]))
        if what == "generate":
            self.deaf -= 1
            if self.deaf < 0:
                self.loaded.remove(json["model"])
                self.gone.set()
        elif json["model"] not in self.loaded:
            if self.loaded:
                assert self.gone.wait(5), "nobody told the other model to go"
            self.loaded.append(json["model"])
        if what == "embed":
            return self._reply(url, {"embeddings": [[0.1] * settings.kb_embed_dim]})
        return self._reply(url, {"message": {"content": "yes"}, "done_reason": "stop"})


def _say(model: str) -> str:
    return llm.chat([{"role": "user", "content": "x"}], model=model, keep_alive=600)


def test_a_request_that_waits_sends_the_other_model_away(monkeypatch):
    server = _Ollama(monkeypatch, [OLD])
    assert _say(NEW) == "yes"
    assert server.asked == [("chat", NEW, 600), ("generate", OLD, 0)], (
        "first the request: only for one that waits does Ollama see to it that the memory is free"
    )


def test_it_insists_until_the_other_one_is_gone(monkeypatch):
    """Ollama forgets the word when somebody else asks for that model and names a time."""
    server = _Ollama(monkeypatch, [OLD])
    server.deaf = 2
    assert _say(NEW) == "yes"
    assert server.asked.count(("generate", OLD, 0)) == 3


def test_a_model_on_the_card_is_left_alone_and_so_are_its_neighbours(monkeypatch):
    """Somebody may let Ollama hold two. A long answer is no reason to send the other one away."""
    server = _Ollama(monkeypatch, ["embed:latest", OLD])
    for name in (OLD, "embed"):
        llm_slot.make_room(name)
    assert not server.asked
    with llm_slot.insisting(OLD):
        time.sleep(0.2)
    assert not server.asked


def test_the_helper_ends_with_the_request(monkeypatch):
    server = _Ollama(monkeypatch, [OLD])
    with pytest.raises(httpx.ReadTimeout), llm_slot.insisting(OLD):
        raise httpx.ReadTimeout("too long")
    server.loaded = [NEW]
    time.sleep(0.2)
    assert not server.asked
    assert not [t for t in threading.enumerate() if t.name == "kb-llm-room" and t.is_alive()]


def test_a_server_that_does_not_take_the_word_is_asked_again(monkeypatch):
    """While a model is loaded Ollama does not even say what is on the card."""
    server, look = _Ollama(monkeypatch, [OLD]), []

    def busy(url, *, timeout):
        look.append(url)
        if len(look) < 3:
            raise httpx.ReadTimeout("loading")
        return server._get(url, timeout=timeout)

    monkeypatch.setattr(httpx, "get", busy)
    assert _say(NEW) == "yes" and len(look) >= 3


def test_the_embedder_insists_on_our_own_card(monkeypatch):
    server = _Ollama(monkeypatch, [OLD])
    monkeypatch.setattr(settings, "kb_embed_url", "")
    assert len(EMBED(["a note"])) == 1
    assert server.asked == [("embed", settings.kb_embed_model, "2m"), ("generate", OLD, 0)]


def test_nobody_is_sent_away_for_an_answer_from_the_other_machine(monkeypatch):
    """What lies on our card is not in its way, and what lies on its own is not ours."""
    server = _Ollama(monkeypatch, [OLD])
    monkeypatch.setattr(settings, "kb_embed_url", "http://10.0.0.254:11434")
    embed.reset_host_health()

    def slow(url, *, json, timeout):
        server.asked.append(url)
        time.sleep(0.2)
        return server._reply(url, {"embeddings": [[0.1] * settings.kb_embed_dim]})

    monkeypatch.setattr(httpx, "post", slow)
    assert len(EMBED(["a note"])) == 1
    assert server.asked == ["http://10.0.0.254:11434/api/embed"]
