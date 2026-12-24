"""kbcore.scrub_rules.SELECTION — text marked in the editor, in a file whose name says logins.

The editor sends the marked lines along with the next prompt. ``bob hunter2`` has no label and
no shape, so only the name of the file can say what it is. Every name and value is invented.
"""

from __future__ import annotations

import json
import random
import string
import time

import pytest

from kbcore.scrub import HIDDEN, scrub, scrub_tree
from kbcore.scrub_lines import scrub_lines

SECRET = "bob hunter2"
END = "\n\nThis may or may not be related to the current task.</ide_selection>"


def marked(path: str, text: str = SECRET, end: str = END) -> str:
    """What Claude Code puts in front of a prompt when lines are marked in the editor."""
    return f"<ide_selection>The user selected the lines 3 to 4 from {path}:\n{text}{end}"


def row(*texts: str) -> str:
    content = [{"type": "text", "text": text} for text in texts]
    record = {"type": "user", "message": {"role": "user", "content": content}}
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False)


@pytest.mark.parametrize(
    "path",
    [
        "/home/me/box-login.txt",
        "/home/me/login",
        "/home/me/Logins.csv",
        "/home/me/login-box.txt",
        "/home/me/my notes/passwords (2).txt",
        "/home/me/passwords-old.csv",
        "/home/me/.aws/credentials",
        "/srv/app/secrets.yaml",
        "/srv/app/api_keys.txt",
        "/srv/app/token.txt",
        "/srv/app/.env",
        "/srv/app/.env.production",
        "/home/me/.netrc",
        "/home/me/.ssh/id_ed25519",
        "/etc/ssl/private/server.key",
        "C:\\Users\\First Last\\Desktop\\logins.txt",
        "C:\\new\\login.txt",  # in a row the beginning of `\\new` looks like a line break
        "login.txt",
    ],
)
def test_all_of_the_marked_text_goes_and_the_path_stays(path):
    lines = "bob hunter2\n\talice  s3cret"
    text = f"{marked(path, lines)}\nWhich of them is for the box?"
    clean, found = scrub(text)
    assert clean == f"{marked(path, '[REDACTED:selection]')}\nWhich of them is for the box?"
    assert found == {"selection": 1}
    assert scrub(clean) == (clean, {})
    for form in (row(text), row(row(text))):
        got, counted = scrub(form)
        assert "hunter2" not in got and "s3cret" not in got and counted == {"selection": 1}
    assert json.loads(scrub(row(text))[0])["message"]["content"][0]["text"] == clean


@pytest.mark.parametrize(
    "path",
    [
        "/srv/app/login.py",
        "/srv/app/LoginPage.tsx",
        "/srv/app/docs/login.md",
        "/srv/app/design.tokens.json",
        "/srv/app/token_counts.csv",
        "/srv/app/.env.example",
        "/srv/app/monkey.txt",
        "/srv/app/passwordless.txt",
        "/home/me/.ssh/id_ed25519.pub",
        "/etc/dhcp/dhcpd.conf",
        "/home/me/login/notes.txt",
    ],
)
def test_what_was_marked_in_another_file_stays(path):
    for text in (marked(path), row(marked(path))):
        assert scrub(text) == (text, {})


def test_a_login_named_in_the_marked_text_of_another_file_hides_nothing():
    text = marked("/srv/app/README.md", "see /home/me/login.txt:\nand then start it")
    assert scrub(text) == (text, {})


def test_the_label_alone_decides_nothing_when_the_editor_marked_nothing():
    text = marked("/home/me/login.txt", "", "\n\nThis may or may not be related to")
    assert scrub(text) == (text, {})


def test_the_search_of_the_prompt_hook_loses_it_too():
    """The hooks make one line of the prompt and cut it at 240 characters: that is the query
    that the log keeps, and often the closing sentence is gone."""
    whole = " ".join(f"{marked('/home/me/box-login.txt')} what is it?".split())
    clean, found = scrub(whole)
    assert SECRET not in clean and clean.endswith("what is it?") and found == {"selection": 1}
    cut = whole[: whole.index(SECRET) + len(SECRET) - 2]
    clean, found = scrub(cut)
    assert clean == f"{cut[: cut.index('bob')]}[REDACTED:selection]" and found == {"selection": 1}


def test_a_cut_text_takes_nothing_of_the_records_behind_it():
    """In a row the text ends where its JSON string ends, whether or not the closing sentence
    is there; and what the hook made of it stands without line breaks."""
    cut = marked("/home/me/box-login.txt", SECRET, "")
    one_line = " ".join(cut.split())
    for text in (cut, one_line, cut + "\\"):
        rows = "\n".join([row("first"), row(text, "the question"), row(marked("/a/b.txt", "kept"))])
        clean, found = scrub_lines(rows)
        records = [json.loads(line)["message"]["content"] for line in clean.split("\n")]
        assert [len(r) for r in records] == [1, 2, 1] and records[0][0]["text"] == "first"
        assert records[1][1]["text"] == "the question" and "kept" in records[2][0]["text"]
        assert "hunter2" not in clean and found == {"selection": 1}


def test_a_reader_gets_the_other_marker_and_it_comes_back_as_the_first():
    shown, _ = scrub(marked("/home/me/.env"), HIDDEN)
    assert shown == marked("/home/me/.env", "[HIDDEN:selection]")
    assert scrub(shown)[0] == marked("/home/me/.env", "[REDACTED:selection]")
    found: dict[str, int] = {}
    assert "hunter2" not in json.dumps(scrub_tree({"a": [marked("/x/creds.txt")]}, found))
    assert found == {"selection": 1}


def test_a_row_and_its_text_lose_the_same():
    """Whatever stands in the marked text: quotes, escapes, line breaks and the signs of JSON."""
    rng = random.Random(20261224)
    signs = string.ascii_letters + string.punctuation * 3 + " \t\n\r\\\"'{}[],:<>" * 4
    for _ in range(2000):
        secret = "Q7" + "".join(rng.choices(signs, k=rng.randint(1, 60))) + "Q7"
        text = f"a {marked('/home/me/box-login.txt', secret)}\nb"
        clean, found = scrub(text)
        assert clean == f"a {marked('/home/me/box-login.txt', '[REDACTED:selection]')}\nb", secret
        assert found == {"selection": 1}
        assert json.loads(scrub(json.dumps({"c": text}))[0])["c"] == clean


@pytest.mark.parametrize(
    "text",
    [
        "<ide_selection>" * 20_000,
        "<ide_selection>The user selected the lines 1 to 2 from " * 6_000,
        "<ide_selection>The user selected the lines 1 to 2 from /x/login.txt:\n" * 5_000,
        "<ide_selection>The user selected the lines 1 to 2 from /x/login.txt:\\n" * 5_000,
        marked("/x/login.txt", "a\n" * 150_000),
        marked("/x/login.txt", " " * 300_000),
        json.dumps(marked("/x/login.txt", "\n" * 150_000)),
        marked("/x/" + "login" * 60_000, "a"),
    ],
    ids=["openings", "without a path", "plain", "in a row", "long", "blanks", "breaks", "name"],
)
def test_a_long_text_takes_no_long_time(text):
    started = time.perf_counter()
    scrub(text)
    assert time.perf_counter() - started < 5
