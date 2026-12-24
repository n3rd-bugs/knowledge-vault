"""Pipeline v2 WP-B1 llm plumbing — multi-model extract_items + factored verify_item.

No network: httpx is monkeypatched to capture the outgoing payload. extract_items
grows additive model/keep_alive overrides (zero behavior change when omitted);
verify_item is the factored judge — it sees ONLY transcript + title/body, parses
strict JSON, and NEVER coerces a non-bool verdict.
"""

from __future__ import annotations

import json

import pytest

from kbcore import llm
from kbcore.config import settings
from kbcore.errors import ExtractionFailed, ExtractorUnavailable


def _capture_post(store: dict, content: str):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": content}}

    def post(url, *, json=None, timeout=None):
        store["payload"] = json
        return _Resp()

    return post


# --- extract_items: additive model/keep_alive params (WP-B2 ensemble plumbing) ---


def test_extract_items_defaults_are_settings_driven(monkeypatch):
    store: dict = {}
    monkeypatch.setattr(llm.httpx, "post", _capture_post(store, json.dumps({"items": []})))
    llm.extract_items("some transcript text")
    payload = store["payload"]
    assert payload["model"] == settings.kb_extract_model
    assert payload["keep_alive"] == settings.kb_llm_keep_alive
    assert payload["options"]["num_ctx"] == settings.kb_llm_num_ctx
    assert payload["options"]["seed"] == llm.EXTRACT_SEED


def test_extract_items_overrides_land_in_payload(monkeypatch):
    store: dict = {}
    monkeypatch.setattr(llm.httpx, "post", _capture_post(store, json.dumps({"items": []})))
    # keep_alive=0 is falsy on purpose: ensemble extras unload immediately so
    # only the primary stays resident (Invariant 8) — 0 must not fall back.
    llm.extract_items("some transcript text", model="granite4.1:8b", keep_alive=0)
    payload = store["payload"]
    assert payload["model"] == "granite4.1:8b"
    assert payload["keep_alive"] == 0
    assert payload["options"]["num_ctx"] == settings.kb_llm_num_ctx, "num_ctx still rides"


# --- verify_item: factored support verdicts ----------------------------------


def test_verify_item_parses_supported_true(monkeypatch):
    store: dict = {}
    content = '{"supported": true, "reason": "stated in the transcript"}'
    monkeypatch.setattr(llm.httpx, "post", _capture_post(store, content))
    out = llm.verify_item("title", "body", "transcript")
    assert out == {"supported": True, "reason": "stated in the transcript"}


def test_verify_item_parses_supported_false(monkeypatch):
    store: dict = {}
    content = '{"supported": false, "reason": "no evidence for the claim"}'
    monkeypatch.setattr(llm.httpx, "post", _capture_post(store, content))
    out = llm.verify_item("title", "body", "transcript")
    assert out == {"supported": False, "reason": "no evidence for the claim"}


@pytest.mark.parametrize(
    "content",
    [
        '{"reason": "verdict key missing"}',  # missing supported
        '{"supported": "true", "reason": "stringly typed"}',  # non-bool: never coerce
        '{"supported": 1, "reason": "int is not bool"}',
        "the transcript clearly supports it",  # not JSON at all
    ],
)
def test_verify_item_malformed_output_raises(monkeypatch, content):
    monkeypatch.setattr(llm.httpx, "post", _capture_post({}, content))
    with pytest.raises(ExtractionFailed):
        llm.verify_item("title", "body", "transcript")


def _judge_says(monkeypatch, *replies) -> list[dict]:
    """llm._chat answers with ``replies`` in turn (an exception is raised); returns the calls."""
    calls: list[dict] = []

    def chat(messages, **kw):
        calls.append({"messages": messages, **kw})
        reply = replies[len(calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(llm, "_chat", chat)
    return calls


@pytest.mark.parametrize("nothing", ["", "<think>never closed", '{"reason": "no verdict"}'])
def test_a_judge_without_a_verdict_is_asked_once_more_at_the_next_seed(monkeypatch, nothing):
    calls = _judge_says(monkeypatch, nothing, '{"supported": false, "reason": "not there"}')
    out = llm.verify_item("t", "b", "transcript", judge_model="judge", keep_alive=600)
    assert out == {"supported": False, "reason": "not there"}
    first, second = calls
    assert (first["seed"], second["seed"]) == (llm._draw_seed("t", "b"), first["seed"] + 1)
    assert {**first, "seed": 0} == {**second, "seed": 0}, "only the draw moves"


def test_a_judge_that_stays_silent_is_no_verdict_after_two_draws(monkeypatch):
    calls = _judge_says(monkeypatch, "", '{"supported": "yes"}')
    with pytest.raises(ExtractionFailed, match="lacks a boolean"):
        llm.verify_item("t", "b", "transcript")
    assert len(calls) == 2


def test_a_verdict_costs_one_call_and_an_outage_is_not_asked_again(monkeypatch):
    calls = _judge_says(monkeypatch, '{"supported": true, "reason": ""}')
    assert llm.verify_item("t", "b", "transcript")["supported"] is True
    assert len(calls) == 1
    calls = _judge_says(monkeypatch, ExtractorUnavailable("ollama is down"))
    with pytest.raises(ExtractorUnavailable):
        llm.verify_item("t", "b", "transcript")
    assert len(calls) == 1


def test_verify_item_factored_contract(monkeypatch):
    store: dict = {}
    content = '{"supported": false, "reason": "not present"}'
    monkeypatch.setattr(llm.httpx, "post", _capture_post(store, content))

    title = "SPI mode decision"
    body = "Use SPI mode 1 because mode 0 reads all zeros."
    transcript = "We chose SPI mode 1 after mode 0 read all zeros on the DRV8706."
    # A near-miss grounding span (NOT a transcript substring): the judge must
    # never see it — factored setups measured -77% hallucinated entities.
    item_quote = "mode 0 read all zeroes on DRV8706"
    assert item_quote not in transcript

    out = llm.verify_item(title, body, transcript, judge_model="qwen3:14b", keep_alive=0)
    assert out == {"supported": False, "reason": "not present"}

    payload = store["payload"]
    assert payload["model"] == "qwen3:14b"
    assert payload["keep_alive"] == 0
    assert payload["format"] == "json", "strict JSON via json_format=True"
    assert payload["options"]["num_ctx"] == settings.kb_llm_num_ctx, "num_ctx rides automatically"
    assert payload["options"]["seed"] == llm._draw_seed(title, body)

    joined = "\n".join(m["content"] for m in payload["messages"])
    assert transcript in joined
    assert title in joined
    assert body in joined
    # Factored: no grounding-span field, and the prompt never even mentions one.
    assert item_quote not in joined
    assert "quote" not in joined.lower()


def test_verify_item_defaults_are_settings_driven(monkeypatch):
    store: dict = {}
    content = '{"supported": true, "reason": "ok"}'
    monkeypatch.setattr(llm.httpx, "post", _capture_post(store, content))
    llm.verify_item("t", "b", "tr")
    payload = store["payload"]
    assert payload["model"] == settings.kb_extract_model
    assert payload["keep_alive"] == settings.kb_llm_keep_alive


# --- quick_check: the two short questions of KB_JUDGE_QUICK -------------------


@pytest.mark.parametrize("question", ["differs", "facts"])
def test_a_quick_check_asks_without_thinking_and_sees_what_the_judge_sees(monkeypatch, question):
    store: dict = {}
    content = '{"says": "mode 1", "differs": null, "facts": [], "supported": true}'
    monkeypatch.setattr(llm.httpx, "post", _capture_post(store, content))
    out = llm.quick_check(question, "SPI mode", "Use mode 1.", "we chose mode 1", judge_model="j")
    assert out == {"supported": True, "reason": ""}
    payload = store["payload"]
    assert (payload["model"], payload["think"], payload["format"]) == ("j", False, "json")
    assert payload["options"]["seed"] == llm._draw_seed("SPI mode", "Use mode 1.")
    system, user = (m["content"] for m in payload["messages"])
    assert f'"{question}"' in system and system == llm.QUICK_CHECKS[question]
    assert user.startswith("Transcript:\nwe chose mode 1\n\n")
    assert "Item title: SPI mode\nItem body: Use mode 1." in user


@pytest.mark.parametrize(
    ("reply", "out"),
    [
        ('"differs": "mode 0, not 1", "supported": false', (False, "mode 0, not 1")),
        ('"differs": "mode 0,\\n not 1", "supported": true', (False, "mode 0, not 1")),
        ('"differs": null, "supported": false', (False, "")),
        ('"differs": "null", "supported": true', (True, "")),  # the word for the value
        ('"differs": "None.", "supported": true', (True, "")),
        (
            '"facts": [{"same": true}], "supported": true, "reason": "all there"',
            (True, "all there"),
        ),
        ('"facts": [{"same": true}, {"same": false}], "supported": true', (False, "")),
        ('"facts": [{"same": true}], "supported": false, "reason": "no"', (False, "no")),
        ('"facts": "none", "supported": true', (True, "")),
        ('"facts": ["a", null, {}], "supported": true', (True, "")),
    ],
)
def test_a_named_difference_counts_whatever_stands_beside_it(monkeypatch, reply, out):
    _judge_says(monkeypatch, "{" + reply + "}")
    assert tuple(llm.quick_check("facts", "t", "b", "transcript").values()) == out


def test_a_quick_check_is_asked_once_more_and_then_gives_no_verdict(monkeypatch):
    calls = _judge_says(monkeypatch, '{"differs": null}', '{"differs": null, "supported": true}')
    assert llm.quick_check("differs", "t", "b", "transcript")["supported"] is True
    assert calls[1]["seed"] == calls[0]["seed"] + 1
    _judge_says(monkeypatch, "", "no")
    with pytest.raises(ExtractionFailed):
        llm.quick_check("differs", "t", "b", "transcript")
