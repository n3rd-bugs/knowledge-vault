"""The owner's page /status: what it shows, for whom it exists, and that it can be switched off.

What the list holds is in test_session_board.py; the way back to the page after signing in is in
test_web_mail.py, beside the only other page that has one.
"""

from __future__ import annotations

import re

import pytest
from starlette.testclient import TestClient

from kbcore import principals, session_board
from kbcore.config import settings
from kbcore.ingest import ingest
from tests.test_session_board import QUIET, kept, looks, report
from tests.test_session_state import ACME, FAKE, asks, calls, minute, result, says, send, typed
from tests.test_web_caps import assert_ghost_identical

TEST_TOKEN = "kbtest-" + "0" * 32
LINK = '\n        <a href="/status">status</a>'
LINE = '\n\n<p><a href="/status">Status: where every project stands</a></p>'


@pytest.fixture()
def app(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    monkeypatch.setattr(settings, "kb_status_days", 3)
    ingest(ACME, "note", "seed", "seed body", tags=["tool:x"])
    from kbweb.server import build_app

    return build_app()


def _client(app, token: str = "") -> TestClient:
    c = TestClient(app, base_url="https://testserver")
    if token:
        assert c.post("/login", data={"token": token}).status_code == 200
    return c


@pytest.fixture()
def owner(app) -> TestClient:
    return _client(app, TEST_TOKEN)


def page(owner: TestClient) -> str:
    answer = owner.get("/status")
    assert answer.status_code == 200, answer.text[:300]
    return answer.text


def words(html: str) -> str:
    """What a reader sees of it, on one line."""
    return " ".join(re.sub(r"<[^>]+>", " ", html.split("<main>")[1]).split())


# ------------------------------------------------------------- what stands there


def test_who_waits_stands_on_top_then_every_project(owner):
    report(3, alerts=[])
    kept("a", 0.2, asks="Shall I push it now?", title="Pump service")
    kept("b", 2, project="globex", machine="", answer="All is green.", title="Tests")
    kept("c", 5, answer="", title="Valve")
    text = words(page(owner))
    assert re.match(r"Status Made \d{4}-\d\d-\d\d \d\d:\d\d UTC\. The text of a session", text)
    assert session_board.ARRIVES in text
    assert text.split(session_board.ARRIVES)[1] == (
        " The KB: No text waits to be read. The last nightly report, 3 hours ago: good."
        f" Waits for you (1) 12 minutes ago {ACME} laptop-1 Pump service asks: Shall I push it now?"
        " globex 2 hours ago Tests All is green."
        f" {ACME} 5 hours ago laptop-1 Valve No answer yet."
    )


def test_an_arriving_piece_is_on_the_page(owner):
    send(typed("Move the pump service."), says("It is moved."), asks("Shall I delete the old one?"))
    text = words(page(owner))
    assert re.search(r"Waits for you \(1\) \d hours? ago", text)
    assert "Move the pump service. asks: Shall I delete the old one?" in text


@pytest.mark.parametrize("together", [False, True])
def test_a_new_message_waits_for_its_own_answer(owner, together):
    old = says("All tests passed.", -4 * 24 * 60)
    request = typed("Run the tests again.", 5)
    if not together:
        send(old)
    sender = f"{ACME}@laptop-2"
    send(*([old, request] if together else [request]), sender=sender)
    pending = f"No answer yet to your message at {minute(5):%Y-%m-%d %H:%M} UTC."
    for tool_only in (False, True):
        if tool_only:
            send(calls("Bash", 7), result(8), sender=sender)
        made = session_board.board()
        assert made.waiting == []
        for text in (words(page(owner)), session_board.as_text(made)):
            assert "laptop-2" in text and pending in text and "All tests passed." not in text
    send(says("One test failed.", 10), sender=sender)
    assert "One test failed." in words(page(owner))


def test_a_quiet_day(owner):
    html = page(owner)
    assert "Waits for you (0) No session waits for you." in words(html)
    assert '<details class="older"' not in html and "callout danger" not in html


def test_a_session_without_news_for_a_day_is_grey_and_an_old_one_is_folded(owner, monkeypatch):
    kept("new", 23)
    kept("day", 25)
    kept("old", 73, asks="Shall I push it?")
    html = page(owner)
    rows = re.findall(r'<article class="hit session( stale)?">.*?<h3>(.*?)</h3>', html, re.DOTALL)
    assert rows == [("", "Title new"), (" stale", "Title day"), (" stale", "Title old")]
    assert html.index("Title day") < html.index('<details class="older">') < html.index("Title old")
    assert "Waits for you (0)" in html and "Quiet for more than 3 days: 1 " in words(html)
    monkeypatch.setattr(session_board, "OLDER_MAX", 1)
    kept("past", 99)
    text = words(page(owner))
    assert "Quiet for more than 3 days: 2, the newest 1 of them" in text and "past" not in text


def test_a_broken_night_is_marked(owner):
    report(3, alerts=[QUIET])
    html = page(owner)
    assert '<div class="callout danger">The KB: ' in html
    assert "3 hours ago: 1 alert, first: failed step(s): summaries" in html


def test_what_a_session_wrote_is_shown_as_text(owner):
    evil = '<script>alert(1)</script><img src=x onerror="alert(2)">'
    kept("a", 1, asks=f"{evil}?", title=evil)
    kept("b", 2, answer=evil, machine=evil, project=f"p{evil}")
    kept("c", 99, answer=evil, title=evil)
    html = page(owner)
    assert "alert(1)" not in re.sub(r"&lt;script&gt;alert\(1\)&lt;/script&gt;", "", html)
    assert "<img" not in html and "onerror=&#34;" in html
    assert html.count("<script") == owner.get("/").text.count("<script")


def test_a_secret_that_only_a_later_rule_knows_is_hidden(owner):
    kept("a", 1, title=f"Token {FAKE}", asks=f"Is {FAKE} right?")
    kept("b", 2, answer=f"It is {FAKE}.")
    kept("c", 99, answer=f"It was {FAKE}.")
    html = page(owner)
    assert "ghp_" not in html and html.count("[HIDDEN:") == 4


def test_every_look_is_counted(owner):
    page(owner)
    page(owner)
    owner.get("/")
    assert looks() == {"web.status": (2, 0)}


# --------------------------------------------------------------- for whom it is


@pytest.mark.parametrize("role", ["guest", "reader", "contributor", "reviewer"])
def test_for_everybody_else_there_is_no_such_page(app, role):
    kept("a", 1, asks="Shall I push it?")
    _pid, token = principals.create_principal("probe", kind="token", role=role)
    principals.grant("probe", ACME, rw=role != "guest")
    c = _client(app, token)
    for path in ("/status", "/status/", "/status/x"):
        assert_ghost_identical(c, path)
    for other in ("/", "/welcome"):
        assert "/status" not in c.get(other).text
    assert looks() == {}


def test_a_visitor_is_sent_to_the_sign_in(app):
    c = _client(app)
    assert_ghost_identical(c, "/status")
    assert c.get("/status", follow_redirects=False).headers["location"] == "/login"
    assert "/status" not in c.get("/login").text


def test_the_links_lead_there(owner):
    start, results = owner.get("/").text, owner.get("/", params={"q": "seed"}).text
    assert LINK in start and LINE in start
    assert LINK in results and LINE not in results, "a list of results has no room for it"
    first = re.search(r"<nav>.*?<a href=\"(.*?)\">", start, re.DOTALL)
    assert first and first.group(1) == "/status"


@pytest.mark.parametrize("days", [0, -1])
def test_switched_off_there_is_no_such_page_and_every_other_is_as_before(owner, monkeypatch, days):
    kept("a", 1, asks="Shall I push it?")
    paths = ("/", "/?q=", "/?q=seed", "/projects", "/timeline", "/review", "/setup", "/mail")
    on = {path: owner.get(path) for path in paths}
    monkeypatch.setattr(settings, "kb_status_days", days)
    for path in ("/status", "/status/", "/status/x"):
        assert_ghost_identical(owner, path)
    for path in paths:
        off = owner.get(path)
        assert off.status_code == 200 and "/status" not in off.text, path
        assert _steady(off.text) == _steady(on[path].text.replace(LINK, "").replace(LINE, "")), path
    c = TestClient(owner.app, base_url="https://testserver")
    unknown, asked = (c.get(p, follow_redirects=False) for p in ("/nothing-here", "/status"))
    assert asked.headers == unknown.headers, "nor does the sign-in remember it"


def test_where_only_public_projects_are_shown_there_is_no_such_page(owner, monkeypatch):
    kept("a", 1, asks="Shall I push it?")
    monkeypatch.setattr(settings, "kb_public_only", True)
    assert_ghost_identical(owner, "/status")
    assert "/status" not in owner.get("/").text


def _steady(html: str) -> str:
    """The form token of a page is new every time."""
    return re.sub(r'(name="csrf" value=")[^"]+', r"\1", html)
