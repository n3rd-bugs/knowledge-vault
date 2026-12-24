"""A quote must point at its passage, and a repaired one must say the same as the source.

The gate asked only whether the quote stands in the transcript: a full stop did. The repair
asks for 95 % of the characters: another port number (0.988) and a lost "not" (0.986) passed,
and the note kept the model's version. Real DB (kb_test) for the gate, the model is a stub.
"""

from __future__ import annotations

import pytest

from kbcore.db import connect
from kbcore.quote_repair import find_span
from kbcore.quote_rules import changed_fact, points_nowhere, true_span
from kbworker.sessions import extract_and_ingest

NOTE = "deploy rules\nRun `make deploy` from a clean master; git gc first. It works, OK. Fixed."


@pytest.mark.parametrize(
    "quote",
    [" ", ".", "3", "OK", "  OK  ", "Fixed.", "8080", "it is fine", "ٹھیک ہے", "已修复", "-" * 40],
)
def test_a_quote_that_stands_in_any_transcript_proves_nothing(quote):
    assert points_nowhere(quote, NOTE)


@pytest.mark.parametrize(
    "quote",
    [
        "make deploy",
        "`git gc`",
        "num_ctx=16384",
        "DRV8706",
        "/etc/hosts",
        "موڈ 1 استعمال کریں",
        "重启服务器",
    ],
)
def test_a_short_command_a_setting_and_other_scripts_are_enough(quote):
    assert not points_nowhere(quote, NOTE)


def test_prose_needs_fifteen_characters():
    assert points_nowhere("the pool is six", NOTE) is False
    assert points_nowhere("the pool is ok", NOTE) is True


@pytest.mark.parametrize(
    ("quote", "source", "changed"),
    [
        ("listens on port 8081", "listens on port 8080", "a number"),
        ("runs v0.31.2", "runs v0.31.1", "a number"),
        ("mask 0xAF", "mask 0xBF", "a number"),
        ("Do set the pin", "Do not set the pin", "a negation"),
        ("it works with a token", "it works without a token", "a negation"),
        ("یہ استعمال کریں", "یہ استعمال نہ کریں", "a negation"),
        ("yeh port use karein", "yeh port use nahi karein", "a negation"),
        ("16384 tokens", "16,384 tokens", None),
        ("wait 5s, it doesn't retry", "wait 5 s; it doesn’t retry", None),
        ("you cannot read it", "you can not read it", None),
        ("Stop it. Write the key.", "1. Stop it.\n2. Write the key.", None),
        ("1. Stop it. 2. Write the key.", "1. Stop it.\n2. Write the key.", None),
        ("ports 8321, 8322, 8323", "ports 8321,8322,8323", None),
        ("ports 8321,8322,8323", "ports 8321, 8322, 8323", None),
        ("ports 8321 8322 8323", "ports 8321, 8322, 8323", None),
        ("pins = [4, 5, 6, 7]", "pins=[4,5,6,7]", None),
        ("after 100, 200, 400 ms", "after 100,200,400 ms", None),
        ("from 192.0.2.1, 192.0.2.2", "from 192.0.2.1,192.0.2.2", None),
        ("until Dec 23, 2026", "until Dec 23,2026", None),
        ("160 000 rows", "160,000 rows", None),
        ("ports 8321, 8322, 8324", "ports 8321,8322,8323", "a number"),
        ("ports 8321, 8323", "ports 8321,8322,8323", "a number"),
        ("ports 83218322", "ports 8321,8322", "a number"),
        ("1.234 rows", "1,234 rows", "a number"),
        ("wait 50 s", "wait 5.0 s", "a number"),
        ("it does not retry", "it does _not_ retry", None),
        ("it does _not_ retry", "it does not retry", None),
        ("never reset it", "__never__ reset it", None),
        ("it does retry", "it does _not_ retry", "a negation"),
        ("the flag ready", "the flag not_ready", None),
    ],
)
def test_only_another_number_or_a_negation_is_another_fact(quote, source, changed):
    assert changed_fact(quote, source) == changed


def test_the_repaired_passage_ends_where_the_quote_ends():
    """The window has about the length of the quote, so the commas that the copy lost cost it
    the last words, and the "not" in them would look like one that the model had added."""
    source = (
        "The controller waits, retries, waits again, logs the fault, closes the relay, and "
        "reports that the pump, the valve and the fan stop, but the heater does not."
    )
    text = f"First the pump. {source} Then it sleeps for an hour."
    quote = source.replace(",", "")
    window, _ratio = find_span(quote, text, 0.95)
    assert window.endswith("but the heater do") and changed_fact(quote, window) == "a negation"
    assert true_span(window, quote, text) == source
    assert changed_fact(quote, source) is None


def test_a_script_without_spaces_keeps_its_passage():
    """Every character of such a text is "inside a word": the passage must not grow."""
    text = (
        "第一步关闭水泵并等待九十秒。然后打开阀门、检查压力、记录数值再重新启动控制器即可完成。结束"
    )
    quote = "打开阀门检查压力记录数值再重新启动控制器"
    window, _ratio = find_span(quote, text, 0.9)
    assert true_span(window, quote, text) == "打开阀门、检查压力、记录数值再重新启动控制器"


def test_a_word_lost_before_the_full_stop_is_seen():
    text = "Older notes. The master token and every machine token can, guests cannot. Next."
    quote = "The master token and every machine token can guests ."
    window, _ratio = find_span(quote, text, 0.9)
    assert "cannot" not in window
    passage = true_span(window, quote, text)
    assert passage.endswith("guests cannot") and changed_fact(quote, passage) == "a negation"


@pytest.mark.parametrize("dots", [" ...", "...", " …", " [...]", " […]"])
def test_dots_say_that_the_passage_goes_on_and_change_nothing(dots):
    """What follows in the text is no part of the quote: here a number, there a "not"."""
    passage = "The relay controller closes the valve when the pump stops."
    text = f"First. {passage} 42 is the default for all hosts, but not for the gateway."
    for quote in (passage + dots, dots.strip() + " " + passage + dots):
        window, _ratio = find_span(quote, text, 0.8)
        found = true_span(window, quote, text)
        assert changed_fact(quote, found) is None
        assert "42" not in found and passage.rstrip(".") in found
    changed = passage.replace("closes", "never closes") + dots
    assert changed_fact(changed, passage) == "a negation"


def _item(title: str, quote: str, body: str = "a note about the bus") -> dict:
    return {"type": "note", "title": title, "body": body, "quote": quote, "tags": []}


TEXT = (
    "The metrics endpoint of the gateway listens on port 8080 and answers within two seconds.\n\n"
    "Do not set the enable pin before the reset line of the DRV8706 has been high for 1 ms.\n\n"
    "The bus runs at 5 MHz, in mode 1, with CPHA=1, MSB first, and with a 4.7 k pull-up.\n\n"
    "Then run make deploy. OK."
)


def test_the_gate_refuses_a_changed_fact_and_an_empty_quote_and_keeps_the_rest(kb):
    port, pin, bus, run = TEXT.split("\n\n")
    items = [
        _item("another port", port.replace("8080", "8081")),
        _item("the opposite", pin.replace("not ", "")),
        _item("commas lost", bus.replace(",", "")),
        _item("a full stop", "."),
        _item("said yes", "OK"),
        _item("the command", "make deploy", body="Roll out with `make deploy` only."),
    ]
    got = extract_and_ingest(TEXT, "acme", "test://quotes", extractor=lambda _t: items)
    assert got == (2, 4)
    with connect() as conn:
        stored = dict(conn.execute("SELECT title, meta->>'quote' FROM items").fetchall())
        (detail,) = conn.execute("SELECT detail FROM review_queue LIMIT 1").fetchone()
    assert stored == {"commas lost": bus, "the command": "make deploy"}
    assert [(r["title"], r["reason"]) for r in detail["quote_rejections"]] == [
        ("another port", "the quote changes a number"),
        ("the opposite", "the quote changes a negation"),
        ("a full stop", "quote too short to prove anything"),
        ("said yes", "quote too short to prove anything"),
    ]


def test_the_gate_stores_a_copy_that_says_the_same(kb):
    text = (
        "The servers of the vault listen on this host alone, on the ports 8321,8322,8323.\n\n"
        "The watcher does _not_ read a file twice when its digest has been stored before, also "
        "after the folder was mounted again under another name."
    )
    ports, twice = text.split("\n\n")
    items = [
        _item("the ports", ports.replace(",", ", ")),
        _item("another port", ports.replace(",", ", ").replace("8323", "8324")),
        _item("read once", twice.replace("_", "")),
        _item("the opposite", twice.replace("_not_ ", "")),
    ]
    assert extract_and_ingest(text, "acme", "test://slips", extractor=lambda _t: items) == (2, 2)
    with connect() as conn:
        stored = dict(conn.execute("SELECT title, meta->>'quote' FROM items").fetchall())
    assert stored == {"the ports": ports, "read once": twice}
