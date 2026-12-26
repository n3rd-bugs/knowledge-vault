"""A quote must point at its passage, and a repaired one must say the same as the source.

The gate asked only whether the quote stands in the transcript: a full stop did. The repair
asks for 95 % of the characters: another port number (0.988) and a lost "not" (0.986) passed,
and the note kept the model's version. Real DB (kb_test) for the gate, the model is a stub.
"""

from __future__ import annotations

import time

import pytest

from kbcore.db import connect
from kbcore.quote_repair import find_span
from kbcore.quote_rules import changed_fact, points_nowhere, true_span
from kbworker.sessions import extract_and_ingest, gate_quotes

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
        ("Stop it. Write the key.", "10) Stop it.\n11) Write the key.", None),
        ("4. Stop it.", "3. Stop it.", None),
        ("… 4. Stop it.", "3. Stop it.", None),
        ("The pool is 16. Stop it.", "The pool is 12. Stop it.", "a number"),
        ("from 8 to 5 V", "from 5 to 8 V", "a number"),
        ("7312. It listens there.", "8081. It listens there.", "a number"),
        ("Not found is fine. Wait.", "404. Not found is fine.\n30. Wait.", "a number"),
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
        ("pull the rope", "pull the knot", None),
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


RULE = (
    "Section numbers are cited in the code and in the tests, so a chapter keeps its own number "
    "when another one is taken out of the plan, and a new chapter always goes to the end."
)


@pytest.mark.parametrize("head", ["Note: ", "The ", "Also, ", "Finding: ", "README.md: "])
@pytest.mark.parametrize(
    "before",
    [
        "The plan names them (see chapter 11). ",
        "The plan has them, the notes do not. ",
        "The largest one is chapter 11:\n",
        "The largest one is chapter 11; ",
        "## Chapter 11\n\n",
        "- the largest one is chapter 11\n- ",
        "1. the notes have none\n2. ",
    ],
)
def test_a_word_in_front_of_a_copy_does_not_reach_into_the_sentence_before(head, before):
    """Such a word has no match in the text. The passage was moved back by its length, and the
    number or the "not" that stands there looked like one that the copy had lost."""
    text = f"Old notes. {before}{RULE} Next."
    window, _ratio = find_span(head + RULE, text, 0.95)
    passage = true_span(window, head + RULE, text)
    assert passage in (RULE, "- " + RULE, "2. " + RULE)
    assert changed_fact(head + RULE, passage) is None


@pytest.mark.parametrize(
    ("before", "source", "quote", "changed"),
    [
        ("See 11. ", "Never restart it", "Always restart it", "a negation"),
        ("See 11. ", "No. The worker is stopped", "Yes, the worker is stopped", "a negation"),
        ("See 11. ", "Never. The worker is stopped", "Yes, the worker is stopped", "a negation"),
        ("The pass runs ", "without\na worker", "with a worker", "a negation"),
        ("The pass runs ", "without\na worker", "only a worker", "a negation"),
        ("Restart it ", "never, the worker stops", "always the worker stops", "a negation"),
        ("Restart it ", "never. The worker stops", "always. The worker stops", "a negation"),
        ("See this. It is ", "8431.\n\nThe worker stops", "several. The worker stops", "a number"),
        ("See this. It is ", "none!\n\nThe worker stops", "all! The worker stops", "a negation"),
        ("See this. Is it ", "none?\n\nThe worker stops", "all? The worker stops", "a negation"),
        ("See this. The limit is ", 'never."\n\nThe worker', 'always." The worker', "a negation"),
        ("See this. ", "30 workers are started", "Many workers are started", "a number"),
        ("", "No. The worker is stopped", "Yes, the worker is stopped", "a negation"),
        ("", "wait(k=10)\n\n    stop the worker", "wait(k=) stop the worker", "a number"),
        ("Do this\n", "3. Stop the worker", "Step 3: Stop the worker", None),
        ("It is chapter 11:\n", "The worker stops", "1. The worker stops", None),
    ],
)
def test_a_changed_start_of_the_passage_is_still_seen(before, source, quote, changed):
    rest = (
        " while the nightly pass runs on the card, because both of them write to the same table, "
        "and the owner has to start the whole pass again on the next day, after the backup."
    )
    text, quote = f"{before}{source}{rest} Next.", quote + rest
    window, _ratio = find_span(quote, text, 0.95)
    assert changed_fact(quote, true_span(window, quote, text)) == changed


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


def test_a_long_row_of_dots_does_not_hold_up_the_night():
    """A progress line or a table of contents, in a quote or in a note that the duplicate scan
    compares. The dots were tried in every possible division, and each one more took half as long
    again: 4 seconds for these 45, a day for the 72 of one line of pytest."""
    line = f"The gate printed {'.' * 45} [ 35%] before the server went down, so it runs again."
    quote = line.replace("down, so", "down so")
    started = time.process_time()
    passage = true_span(line, quote, f"First. {line} Next.")
    assert passage == line and changed_fact(quote, passage) is None
    assert time.process_time() - started < 1


def _item(title: str, quote: str, body: str = "a note about the bus") -> dict:
    return {"type": "note", "title": title, "body": body, "quote": quote, "tags": []}


TEXT = (
    "The metrics endpoint of the gateway listens on port 8080 and answers within two seconds.\n\n"
    "Do not set the enable pin before the reset line of the DRV8706 has been high for 1 ms.\n\n"
    "The bus runs at 5 MHz, in mode 1, with CPHA=1, MSB first, and with a 4.7 k pull-up.\n\n"
    "Then run make deploy. OK."
)


@pytest.mark.parametrize(
    ("source", "quote", "keep"),
    [
        ("We must not restart the queue on deploy", "restart the queue on deploy", False),
        ("It does not work on Windows without WSL", "works on Windows without WSL", False),
        (
            "It does not work on Windows without WSL. It can work on Windows without WSL.",
            "works on Windows without WSL",
            True,
        ),
        (
            "The worker must not restart the queue on every deploy.",
            "The worker must restart the queue on every deploy.",
            False,
        ),
        ("We no longer use the old queue", "use the old queue", False),
        ("We never restart the queue", "restart the queue", False),
        ("Do not\n" + " " * 40 + "restart the queue", "restart the queue", False),
        ("It runs without a local database", "a local database", False),
        ("We don't restart the queue", "restart the queue", False),
        ("مت استعمال کریں", "استعمال کریں", False),
        ("bina ijazat ke", "ijazat ke", False),
        ("nicht neu starten", "neu starten", False),
        ("sans le serveur local", "le serveur local", False),
        ("nunca reiniciar la cola", "reiniciar la cola", False),
        ("The limit is 16384", "The limit is 163", False),
        ("The limit is １６３８４", "The limit is １６３", False),
        ("Use port 8803", "Use port 880", False),
        ("We allow 12.75 seconds", "We allow 12", False),
        ("We allow 12.75 seconds", "75 seconds", False),
        ("We allow 12.75 seconds.", "We allow 12.75", True),
        ("We allow 16,384 rows", "We allow 16", False),
        ("The voltage is unstable under load", "stable under load", False),
        ("restart the queues", "restart the queue", True),
        ("The limit is 16384.", "The limit is 16384", True),
        ("Not here, but restart the queue", "restart the queue", True),
        ("Do not restart the queue. Now restart the queue.", "restart the queue", True),
        ("The limit is 16384. The limit is 163.", "The limit is 163", True),
        ("第一步关闭水泵并等待九十秒。", "关闭水泵并等待", True),
    ],
)
def test_the_gate_needs_one_occurrence_with_intact_edges(source, quote, keep):
    kept, rejected, _ = gate_quotes([_item("test", quote, body=quote)], source, 0.95)
    assert bool(kept) == keep and rejected == int(not keep)


def test_a_quote_that_was_cut_inside_a_word_is_stored_whole():
    """One in forty lacks some letters at an end. Hardly any of them says something else."""
    source = "The night restarts the queues at 01:45, after the backup."
    quote = "tarts the queues at 01:45, after the back"
    kept, rejected, _ = gate_quotes([_item("test", quote, body="x")], source, 0.95)
    assert rejected == 0 and kept == [({**_item("test", source[10:-1], body="x")}, None)]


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
        _item("a word in front", "Note: " + twice),
    ]
    assert extract_and_ingest(text, "acme", "test://slips", extractor=lambda _t: items) == (3, 2)
    with connect() as conn:
        stored = dict(conn.execute("SELECT title, meta->>'quote' FROM items").fetchall())
    assert stored == {"the ports": ports, "read once": twice, "a word in front": twice}
