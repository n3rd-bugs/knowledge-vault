"""An extractor reply in an unusual shape costs at most one item, never the session.

The request asks for JSON without a schema. One item whose body was a list of steps raised
AttributeError behind the parser, for the whole session and again on every night, and a reply
without a list of items read as "nothing found" although it said something.

No network: httpx.post answers with scripted replies.
"""

from __future__ import annotations

import json

import pytest

from kbcore import llm
from kbcore.items import get_item
from kbworker.sessions import extract_and_ingest
from tests.test_llm_extract_retry import _counters, _dumps, _script  # noqa: F401 — autouse fixture

ITEM = {"type": "gotcha", "title": "t", "body": "b", "quote": "q", "tags": ["lang:python"]}


@pytest.fixture
def ask(monkeypatch):
    """``ask(reply, ...)``: what one extraction returns when the model answers with these
    replies, and how many times it was asked."""

    def run(*replies: object) -> tuple[list[dict], int]:
        store: dict = {}
        texts = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        monkeypatch.setattr(llm.httpx, "post", _script(store, texts))
        return llm.extract_items("some transcript text"), len(store["payloads"])

    return run


@pytest.mark.parametrize(
    ("field", "given", "want"),
    [
        ("body", ["stop the worker", "start it again"], "stop the worker\nstart it again"),
        ("body", ["port", 8080], "port\n8080"),
        ("body", 16384, "16384"),
        ("title", ["two", "words"], "two words"),
        ("title", 3.3, "3.3"),
        ("title", {"text": "t"}, None),
        ("quote", ["first line", "second line"], "first line\nsecond line"),
        ("quote", {"text": "q"}, None),  # the quote gate refuses it, and counts it
        ("type", ["gotcha"], "gotcha"),
        ("tags", "lang:python, tool:docker,", ["lang:python", "tool:docker"]),
        ("tags", {"lang": "python"}, []),
    ],
)
def test_a_field_in_another_shape_is_read_as_text(ask, field, given, want):
    items, calls = ask({"items": [{**ITEM, field: given}, ITEM]})
    assert items == [{**ITEM, field: want}, ITEM]
    assert calls == 1


@pytest.mark.parametrize("reply", [ITEM, {"items": ITEM}, [ITEM]])
def test_one_item_without_the_list_around_it_is_a_list_of_one(ask, reply):
    assert ask(reply) == ([ITEM], 1)


@pytest.mark.parametrize("nothing", ["{}", '{"items": null}', '{"items": []}', "[]", "null"])
def test_an_empty_answer_means_nothing_found_and_is_not_asked_again(ask, nothing):
    assert ask(nothing) == ([], 1)


@pytest.mark.parametrize(
    "reply",
    [
        {"knowledge": [ITEM]},
        {"note": "nothing worth keeping"},
        {"items": "none"},
        {"items": ["just a sentence"]},
        {"items": [{**ITEM, "body": {"step": 1}}]},
    ],
)
def test_an_answer_without_items_is_asked_once_more(ask, reply):
    assert ask(reply, {"items": [ITEM]}) == ([ITEM], 2)
    assert llm.JSON_COUNTERS == {"retry_ok": 1, "salvaged": 0, "failed": 0}
    (dump,) = _dumps()  # what the model wrote is kept, like every reply that was no use


def test_the_second_question_says_what_was_missing(monkeypatch):
    store: dict = {}
    replies = [json.dumps({"note": "x"}), json.dumps({"items": [ITEM]})]
    monkeypatch.setattr(llm.httpx, "post", _script(store, replies))
    llm.extract_items("some transcript text")
    prompt = store["payloads"][1]["messages"][0]["content"]
    assert "Your previous answer held no list of items" in prompt
    assert "not valid JSON" not in prompt


@pytest.mark.parametrize(
    "reply", [{"note": "nothing"}, {"items": [{**ITEM, "body": {"step": 1}}]}, "<think>cut"]
)
def test_two_answers_without_items_read_as_nothing_found_not_as_a_failure(ask, reply):
    """A failure would come back every night, because the seeds are fixed, and after three
    nights it would retire the session with all its later windows."""
    from kbcore import llm_items

    before = llm_items.COUNTS["replies_without_items"]
    assert ask({"note": "x"}, reply) == ask(reply, {"note": "x"}) == ([], 2)
    assert llm.JSON_COUNTERS["failed"] == 0
    assert llm_items.COUNTS["replies_without_items"] == before + 2


def test_an_item_nobody_can_read_is_left_out_and_counted(ask):
    from kbworker import drainstats

    drainstats.reset_cohort_stats(4)
    items, calls = ask({"items": [ITEM, {**ITEM, "body": {"step": 1}}, "a sentence"]})
    assert (items, calls) == ([ITEM], 1)
    drainstats.record_deferral_pressure()
    assert drainstats._COHORT_STATS["extract_shape"]["items_dropped"] == 2
    drainstats.reset_cohort_stats(4)
    drainstats.record_deferral_pressure()
    assert drainstats._COHORT_STATS["extract_shape"]["items_dropped"] == 0


def test_a_session_with_a_list_for_a_body_is_stored(kb, monkeypatch):
    text = "To rotate the key: stop the worker, write the new key, start the worker again."
    item = {
        "type": ["runbook"],
        "title": "rotate the key",
        "body": ["Stop the worker.", "Write the new key.", "Start the worker again."],
        "quote": "stop the worker, write the new key, start the worker again",
        "tags": "tool:systemd",
    }
    monkeypatch.setattr(llm.httpx, "post", _script({}, [json.dumps({"items": [item]})]))
    assert extract_and_ingest(text, "acme", "test://shape") == (1, 0)
    from kbcore.db import connect

    with connect() as conn:
        (item_id,) = conn.execute("SELECT id FROM items").fetchone()
    stored = get_item(item_id)
    assert stored.body == "Stop the worker.\nWrite the new key.\nStart the worker again."
    assert (stored.type, stored.tags) == ("runbook", ["tool:systemd"])
