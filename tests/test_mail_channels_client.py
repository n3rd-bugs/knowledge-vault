"""Channels through the real kb-mail.sh, as the sessions use them (rules: test_mail_channels.py).

Three sessions on two machines, of three projects that share no pool.
"""

from __future__ import annotations

import re

import pytest

from kbcore import mail, mail_channels, mail_posts, principals, scope
from kbcore.config import settings
from kbcore.ingest import ingest
from tests.test_session_mail_client import (  # noqa: F401 — app and server are fixtures
    LIMIT,
    NO_MAIL,
    REFUSED,
    Box,
    _ok,
    app,
    server,
)


@pytest.fixture()
def boxes(server, tmp_path):  # noqa: F811 — the fixture imported above
    for project in ("acme", "ax3"):
        ingest(project, "note", "seed", f"seed body of {project}")
    return (
        Box(tmp_path, "pc", server),
        Box(tmp_path, "server", server, "acme"),
        Box(tmp_path, "server", server, "ax3"),
    )


@pytest.fixture()
def cpu(boxes):
    """The channel, with the first two sessions in it."""
    channel = mail_channels.create_channel("cpu", "Who uses the CPU of the server, and when")
    for box, purpose in zip(boxes[:2], ("Runs the live trader", "Builds firmware"), strict=True):
        _ok(box.run("register", purpose))
        _ok(box.run("join", "cpu", "I need the CPU at times"))
    for member in mail_channels.get_channel(channel).asking:
        mail_channels.decide(channel, member.address, admit=True)
    for box in boxes[:2]:
        _ok(box.run("inbox"))  # the notice that it is in
    return channel


def _web_address() -> str:
    return "https://web.example.com/mail/channel/"


def test_a_session_registers_asks_and_is_let_in(boxes, monkeypatch):
    monkeypatch.setattr(settings, "kb_web_public_url", "https://web.example.com/")
    pc, _, _ = boxes
    assert "There are no channels yet" in _ok(pc.run("channels"))
    channel = mail_channels.create_channel("cpu", "Who uses the CPU of the server, and when")
    listed = _ok(pc.run("channels"))
    assert "Purpose: Who uses the CPU of the server, and when" in listed
    assert "In it: nobody yet" in listed

    for command in ("whoami", "inbox"):
        assert 'register "What I do"' in _ok(pc.run(command)), command
    refused = pc.run("join", "cpu", "The release gate needs a quiet server")
    assert refused.returncode == REFUSED and b'register "What I do"' in refused.stderr
    assert "is registered" in _ok(pc.run("register", 'Runs the live trader: "Alpaca"'))
    assert 'Purpose: Runs the live trader: "Alpaca"' in _ok(pc.run("whoami"))
    assert "register" not in _ok(pc.run("inbox"))

    asked = _ok(pc.run("join", "cpu", "The release gate needs a quiet server"))
    assert re.search(rf"{_web_address()}{channel}$", asked, re.MULTILINE), asked
    assert "you asked to join" in _ok(pc.run("channels"))
    not_in = pc.run("post", "cpu", "Gate", "-m", "x")
    assert not_in.returncode == REFUSED and b"not in the channel" in not_in.stderr

    (asking,) = mail_channels.get_channel(channel).asking
    assert asking.purpose == 'Runs the live trader: "Alpaca"'
    assert asking.reason == "The release gate needs a quiet server"
    mail_channels.decide(channel, asking.address, admit=True)
    told = _ok(pc.run("inbox"))
    assert "from the KB itself" in told and "You are now in the channel cpu" in told
    assert "you are in it" in _ok(pc.run("channels"))
    assert "is already in the channel" in _ok(pc.run("join", "cpu", "again"))


def test_first_come_first_served_on_the_board(boxes, cpu):
    pc, firmware, _ = boxes
    first = _ok(pc.run("post", "cpu", "Release gate", "-m", "Please no builds.", "--until", "9h"))
    assert "Post 1 in cpu: sent to 1 other session(s)." in first
    assert "It stays on the board until 20" in first and "before yours" not in first

    # The second one learns at once who was there first, without waking for it.
    second = _ok(firmware.run("post", "cpu", "Yocto build", "-m", "6 cores", "--until", "2h"))
    assert "On the board before yours:" in second
    assert "post 1 from trader/pc" in second and "Release gate" in second

    board = _ok(pc.run("board", "cpu"))
    assert board.index("Release gate") < board.index("Yocto build")
    assert "acme/server: Builds firmware" in board
    _ok(pc.run("inbox"))
    in_full = _ok(firmware.run("board", "cpu", "#2"))
    assert "| 6 cores" in in_full and re.search(r"Read by: trader/pc 20\d\d-", in_full)
    assert "Read by: acme/server not yet" in _ok(pc.run("board", "cpu", "1"))

    down = _ok(pc.run("take-down", "cpu", "1"))
    assert "Post 1 is off the board of cpu" in down
    told = _ok(firmware.run("inbox"))
    assert "Off the board of cpu: no. 1, Release gate" in told and "from the KB itself" in told
    assert "Release gate" not in _ok(pc.run("board", "cpu"))


def test_a_post_wakes_the_others_and_a_reply_goes_to_everyone(boxes, cpu):
    pc, firmware, ax3 = boxes
    waiting = firmware.start("wait")
    try:
        _ok(pc.run("post", "cpu", "Need the CPU?", "-m", "Who builds tonight?"))
        out, err = waiting.communicate(timeout=20)
    finally:
        waiting.kill()
    assert waiting.returncode == 0, err
    assert b"verified=trader/pc claimed=- channel=cpu" in out

    text = _ok(firmware.run("inbox"))
    assert "from trader/pc in the channel cpu, post 1" in text
    number = re.search(r"#(\d+) \(no\. \d+\) from trader/pc in the channel", text).group(1)
    answer = _ok(firmware.run("reply", number, "-m", "I do, from 20:00Z."))
    assert "Post 2 in cpu: sent to 1 other session(s)." in answer
    _ok(firmware.run("done", number))
    heard = _ok(pc.run("inbox"))
    assert "from acme/server in the channel cpu, post 2" in heard
    assert "| I do, from 20:00Z." in heard
    # No pool: the same two sessions cannot write to each other directly.
    direct = pc.run("send", "acme/server", "Hi", "-m", "x")
    assert direct.returncode == REFUSED and b"there is no mailbox" in direct.stderr
    assert b"not in the channel" in ax3.run("board", "cpu").stderr


def test_a_post_whose_answer_was_lost_is_not_posted_twice(boxes, cpu):
    pc, firmware, _ = boxes
    _ok(firmware.run("post", "cpu", "Yocto build", "-m", "6 cores", "--until", "2h"))
    pc.stub_curl(
        'n=$(cat "$HOME/n" 2>/dev/null || echo 0); echo $((n + 1)) >"$HOME/n"\n'
        'out=$(/usr/bin/curl "$@"); [ "$n" -gt 0 ] || exit 56; printf "%s" "$out"'
    )
    posted = pc.run("post", "cpu", "Gate", "-m", "x", "--until", "1h")
    answer = _ok(posted)
    assert "Post 2 in cpu was already sent" in answer
    assert "On the board before yours:" in answer and "Yocto build" in answer
    assert "in the channel cpu, post 2" in _ok(firmware.run("inbox"))
    with scope.use_principal(principals.resolve_name("trader@pc")):
        assert [p.no for p in mail_posts.board("cpu")[1]] == [1, 2]
        assert mail.sent() == [], "a post is not listed as a message of its own"


def test_leaving_says_what_is_still_on_the_board(boxes, cpu):
    pc, firmware, _ = boxes
    _ok(pc.run("post", "cpu", "Gate", "-m", "x", "--until", "1h"))
    left = _ok(pc.run("leave", "cpu"))
    assert "trader/pc has left cpu." in left and "your post(s) 1" in left
    assert pc.run("leave", "cpu").returncode == REFUSED
    _ok(pc.run("take-down", "cpu", "1"))
    assert "Nothing is on the board." in _ok(firmware.run("board", "cpu"))


@pytest.mark.parametrize(
    ("command", "why"),
    [
        (("post", "cpu", "No text given"), "nothing"),
        (("post", "cpu", "S", "-m", "x", "--until", "18:30"), "18:30Z"),
        (("post", "cpu", "S", "-m", "x", "--until", ""), "needs a value"),
        (("post", "no-such", "S", "-m", "x"), "there is no channel"),
        (("post", "cpu", "-m", "x"), "use: post CHANNEL"),
        (("send", "acme/server", "S", "-m", "x", "--until", "1h"), "'post' only"),
        (("join", "cpu"), "use: join CHANNEL"),
        (("register",), "use: register"),
        (("board",), "use: board CHANNEL"),
        (("board", "cpu", "two"), "Give its number"),
        (("board", "cpu", "7"), "there is no post 7"),
        (("take-down", "cpu"), "use: take-down"),
        (("take-down", "cpu", "7"), "has no post 7"),
        (("leave", "cpu load?x=1&y"), "there is no channel"),
    ],
)
def test_wrong_use_is_explained(boxes, cpu, command, why):
    proc = boxes[0].run(*command)
    assert proc.returncode == REFUSED
    if why != "nothing":
        assert why in proc.stderr.decode(), proc.stderr
    assert mail_posts.posts_for_owner(cpu) == ([], [])


def test_the_limit_for_posts_has_its_own_code(boxes, cpu, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_channel_hourly_limit", 1)
    pc = boxes[0]
    _ok(pc.run("post", "cpu", "One", "-m", "x"))
    over = pc.run("post", "cpu", "Two", "-m", "x")
    assert over.returncode == LIMIT and b"1 posts for this hour" in over.stderr
    _ok(pc.run("post", "cpu", "Stop now", "-m", "x", "--urgent"))


def test_a_held_wait_is_not_ended_by_an_ordinary_post_but_by_an_urgent_one(boxes, cpu):
    pc, firmware, _ = boxes
    _ok(pc.run("post", "cpu", "Later", "-m", "x"))
    held = firmware.run("wait", "--hold", "1h", "--for", "0")
    assert held.returncode == 0 and b"subject=Later" in held.stdout, "the end of --for shows it"
    _ok(firmware.run("inbox"))
    assert firmware.run("wait", "--for", "0").returncode == NO_MAIL
    waiting = firmware.start("wait", "--hold", "1h")
    try:
        _ok(pc.run("post", "cpu", "The server must be quiet now", "-m", "x", "--urgent"))
        out, _ = waiting.communicate(timeout=20)
    finally:
        waiting.kill()
    assert b"urgent=yes subject=The server must be quiet now" in out
