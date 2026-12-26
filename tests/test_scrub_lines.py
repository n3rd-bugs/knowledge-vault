"""kbcore.scrub_lines — a queue row keeps every transcript line whole while it is scrubbed.

The drain reads a session row line by line as JSON and drops a line that does not parse, with
the message in it. All secrets here are invented.
"""

from __future__ import annotations

import hashlib
import json
import random
import time

import pytest

from kbcore import db, ingest_queue, scrub_previous
from kbcore.config import settings
from kbcore.scrub import scrub
from kbcore.scrub_lines import scrub_lines
from kbworker.sessions import assemble_text

GHP = "ghp_" + "0" * 36
PW = "hunter42secret"
BEGIN, END = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
KEY = [BEGIN, "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7", "abc=", END]
# The case: a secret that this server knows is made of digits only. Where it stands as a number,
# its marker breaks the line.
NUMBER = 202612240815
BROKEN = {"id": NUMBER}
MENDED = {"id": "[REDACTED:kb_notify_token]"}


@pytest.fixture(autouse=True)
def _a_secret_of_this_server_is_a_number(monkeypatch):
    monkeypatch.setattr(settings, "kb_notify_token", str(NUMBER))


def _line(record: object) -> str:
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False)


def _parses(line: str) -> bool:
    try:
        json.loads(line)
    except ValueError:
        return False
    return True


def test_a_line_that_the_scrub_would_break_is_scrubbed_value_by_value():
    line = _line({"say": f"set password={PW} now", **BROKEN, "n": 12, "ok": True, "none": None})
    assert not _parses(scrub(line)[0]), "the premise: as text the line is lost"
    clean, found = scrub_lines(line)
    assert json.loads(clean) == {
        "say": "set password=[REDACTED:credential] now",
        **MENDED,
        "n": 12,
        "ok": True,
        "none": None,
    }
    assert found == {"credential": 1, "kb_notify_token": 1}
    assert clean == _line(json.loads(clean)), "written compactly, as the client does"


@pytest.mark.parametrize("extra", [{}, BROKEN])
def test_a_quoted_password_goes_whole_and_the_next_field_stays(extra):
    record = {"password": 'correct horse "blue" 42', "user": "keep"}
    row = _line({**record, **extra})
    clean, found = scrub_lines(row)
    assert json.loads(clean) == {
        "password": "[REDACTED:credential]",
        "user": "keep",
        **(MENDED if extra else {}),
    }
    assert found["credential"] == 1
    assert scrub_lines(clean) == (clean, {})


def test_a_resend_hash_uses_the_same_rules_to_mend_a_line():
    text = '#define WIFI_PASS "hunter42"'
    row = _line({"say": text, **BROKEN})
    stored = _line({"say": text, **MENDED})
    assert scrub_previous.content_hashes(row)[0] == hashlib.sha256(stored.encode()).hexdigest()
    assert text not in json.loads(scrub_lines(row)[0])["say"]


def test_nothing_of_a_broken_line_comes_back_unread():
    """Written again from the original, the line must not bring back what the scrub of the text
    had removed: a value that only its key gives away, a secret in a key, and a private key as
    a list of its lines."""
    record = {"password": PW, GHP: "x", "deep": [{"token": PW}, 7], "lines": [*KEY, 1], **BROKEN}
    clean, found = scrub_lines(_line(record))
    assert json.loads(clean) == {
        "password": "[REDACTED:credential]",
        "[REDACTED:github_token]": "x",
        "deep": [{"token": "[REDACTED:credential]"}, 7],
        "lines": ["[REDACTED:private_key]", 1],
        **MENDED,
    }
    assert found == {"credential": 2, "github_token": 1, "private_key": 1, "kb_notify_token": 1}


def test_a_line_without_a_secret_stays_byte_for_byte():
    """Its bytes are its identity: the queue recognises a chunk by the hash of its text."""
    line = '{"a" : 1,  "b":[{"secret":1e5},[true,1,23,456789012]], "c": "\\ud83e \\u00e9"}'
    assert not _parses(scrub(line)[0]), "the premise: brackets were taken for a value"
    assert scrub_lines(line) == (line, {})


def test_every_other_line_is_what_the_scrub_makes_of_it():
    good = f'{{"say": "password={PW}", "spaced":  1}}'
    rows = [good, "not json, password=" + PW, _line(BROKEN | {"t": GHP}), "", good, "last"]
    clean, found = scrub_lines("\n".join(rows))
    lines = clean.split("\n")
    assert [lines[i] for i in (0, 1, 3, 4, 5)] == [scrub(rows[i])[0] for i in (0, 1, 3, 4, 5)]
    assert json.loads(lines[2]) == MENDED | {"t": "[REDACTED:github_token]"}
    assert found == {"credential": 3, "github_token": 1, "kb_notify_token": 1}


def test_a_key_in_plain_text_beside_transcript_lines():
    """The one case in which lines are gone after the scrub: a key of several lines became one
    marker. Every other line must still be held against its own original."""
    mention = [_line({"say": f"where is {BEGIN}"}), _line({"say": f"before {END}"})]
    broken = _line({"t": GHP, **BROKEN})
    clean, found = scrub_lines("\n".join([broken, "cat key.pem", *KEY, *mention, broken, "bye"]))
    first, *rest, last, bye = clean.split("\n")
    assert json.loads(first) == json.loads(last) == {"t": "[REDACTED:github_token]", **MENDED}
    assert [*rest, bye] == ["cat key.pem", "[REDACTED:private_key]", *mention, "bye"]
    assert found == {"github_token": 2, "private_key": 1, "kb_notify_token": 2}


def test_a_half_surrogate_in_a_rewritten_line_can_be_stored():
    """JSON.stringify escapes the half of a cut emoji. Written again it would be a character
    that no UTF-8 encoder takes, and the submission would end in an error."""
    line = f'{{"id":{NUMBER},"say":"cut \\ud83e"}}'
    clean, _ = scrub_lines(line)
    assert json.loads(clean.encode("utf-8"))["say"] == "cut \ufffd"


def test_a_line_nested_too_deep_to_walk_loses_its_secret_all_the_same():
    """Python gives up a thousand levels down. No client writes such a line, but it must not end
    the submission with an error, and not bring the secret back either."""
    deep = "[" * 3000 + _line({"t": f"password={PW}", **BROKEN}) + "]" * 3000
    clean, found = scrub_lines(deep + "\nplain")
    assert PW not in clean and clean.endswith("\nplain") and found["credential"] == 1


def _random_value(rng: random.Random, depth: int = 0) -> object:
    roll = rng.random()
    if roll < 0.12:
        return f"text {rng.choice([GHP, 'sk-' + 'a' * 30, 'tk_' + 'b' * 20])} text"
    if roll < 0.2:
        return rng.choice([f'export DB_PASSWORD={PW}\nnext "line"', f"-u me:{PW}"])
    if roll < 0.4:
        plain = ["token:", "sort -u", "https://a.b", "x@y"]
        return rng.choice([BEGIN, END, f"x {BEGIN} y", f"x {END} y", *plain])
    if roll < 0.55 or depth > 3:
        return rng.choice([1, 2.5, True, None, NUMBER, "plain", 'say "hi"', "a\\b", "é→", KEY])
    if roll < 0.75:
        return [_random_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    out: dict[str, object] = {}
    for _ in range(rng.randint(0, 4)):
        if rng.random() < 0.2:
            out[rng.choice(["password", "client_secret", "apiKey"])] = PW
        else:
            out[rng.choice("abcdefgh")] = _random_value(rng, depth + 1)
    return out


def test_whatever_a_record_holds_it_parses_and_holds_no_secret():
    rng = random.Random(20261223)
    rewritten = 0
    for _ in range(600):
        rows = [_line({"n": i, "v": _random_value(rng)}) for i in range(rng.randint(1, 5))]
        rows.insert(rng.randint(0, len(rows)), rng.choice(["", "plain text", f"token={PW}"]))
        clean, found = scrub_lines("\n".join(rows))
        after = clean.split("\n")
        assert len(after) == len(rows)
        for old, new in zip(rows, after, strict=True):
            assert _parses(new) or not _parses(old), old
            as_text = scrub(old)[0]
            rewritten += new != as_text
            assert new == as_text or not _parses(as_text)
        known = (GHP, PW, "a" * 30, "b" * 20, str(NUMBER), KEY[1])
        secrets = [s for s in known if s in "\n".join(rows)]
        assert not [s for s in secrets if s in clean], clean
        assert bool(found) == bool(secrets)
    assert rewritten > 100, "the premise: some of these lines break as text"


def test_a_full_row_is_scrubbed_quickly():
    """1 MB rows arrive some 600 times a day. Measured 0.13 s for one of tool output, and as much
    for one long line that has to be written again. The time of this process counts, not the
    clock: other work on a busy machine does not."""
    tool = {"content": "def f(token, password=None):\n    return token\n" * 60, "id": "t", "n": 7}
    rows = _line({"type": "user", "message": tool, "toolUseResult": f"password={PW} " * 3})
    long = {"t": GHP, **BROKEN, "lines": [f"line {i} of the listing" for i in range(20_000)]}
    for text in ("\n".join([rows] * (1_000_000 // len(rows))), _line(long)):
        started = time.process_time()
        clean, _ = scrub_lines(text)
        assert time.process_time() - started < 1.5
        assert all(_parses(line) for line in clean.split("\n"))


# --- at the queue's door ---------------------------------------------------------------


@pytest.mark.usefixtures("kb")
def test_a_queued_session_keeps_the_messages_that_would_have_been_lost():
    def message(text: str, **more: object) -> str:
        return _line(
            {"type": "assistant", "message": {"role": "assistant", "content": text}, **more}
        )

    rows = "\n".join(
        [
            message("First we moved the service."),
            message("It has a number in its record.", **BROKEN),
            message(f"The closing summary. It now runs with password={PW}"),
        ]
    )
    qid = ingest_queue.enqueue("acme", rows, source_uri="session:lines-1").id
    with db.connect() as conn:
        stored, meta = conn.execute(
            "SELECT content, meta FROM ingest_queue WHERE id = %s", (qid,)
        ).fetchone()
    assert PW not in stored and str(NUMBER) not in stored
    assert all(_parses(line) for line in stored.split("\n"))
    assert meta["redactions"] == {"credential": 1, "kb_notify_token": 1}
    assert assemble_text(stored).split("\n\n") == [
        "First we moved the service.",
        "It has a number in its record.",
        "The closing summary. It now runs with password=[REDACTED:credential]",
    ]
    assert ingest_queue.enqueue("acme", rows, source_uri="session:lines-1").id is None, "Inv. 3"
