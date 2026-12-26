"""The review lists: what waits for the owner comes first, a page at a time, with the notes' texts
(kbcore.review_list), on the web page, the command line, MCP and REST."""

import asyncio
import re

import httpx
import pytest
from fastmcp import Client
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient
from typer.testing import CliRunner

from kbcore import notify, principals, review_list, scope
from kbcore.config import settings
from kbcore.db import transaction
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest
from kbcore.review import list_open_review, queue_review
from kbcore.review_recency import HOLD_KEY, hold_reason
from kbworker import digest

TOKEN = "kbtest-" + "0" * 32
HELD = {
    "suggested_resolution": {"keep": 1, "retire": 2, "rule": "margin"},
    HOLD_KEY: {
        "kind": "newer_retire",
        "keep": 1,
        "retire": 2,
        "gap_days": 9.0,
        "reason": hold_reason(9.0),
    },
}


def _note(title: str, body: str = "", project: str = "acme", trust: str = "unverified") -> int:
    return ingest(project, "note", title, body or f"{title} says so", uri=title, trust=trust)


def _machine_note(title: str, **how) -> int:
    return queue_review(_note(title, **how), "unverified_extraction", {"rejected_count": 0})


def _pair(a: int, b: int, **detail) -> int:
    return queue_review(a, "contradiction", {"a_id": a, "b_id": b, **detail})


def _ids(found: review_list.ReviewPage) -> list[int]:
    return [e.queue_id for e in found.entries]


def _titles(entry) -> list[tuple[str, str]]:
    return [(n.role, n.title) for n in entry.notes]


# --- what a page holds ------------------------------------------------------------------


def test_the_list_starts_with_what_only_the_owner_can_settle(kb):
    old, new = _note("the pump runs at 24 V"), _note("the pump runs at 12 V")
    _machine_note("a note that triage judges")
    _pair(old, new)
    held = _pair(_note("held A"), _note("held B"), **HELD)
    proposal = queue_review(_note("a proposal"), "web_contribution", {"origin": "web"})
    red = queue_review(None, "search_regression", {"observed_hit_at_5": 0.9})

    found = review_list.page()
    assert _ids(found) == [red, proposal, held], "the newest first"
    assert found.open == {
        "waiting": 3,
        "unverified_extraction": 1,
        "contradiction": 2,
        "dup_cluster": 0,
        "search_regression": 1,
        "web_contribution": 1,
        "all": 5,
    }
    assert found.before is None
    assert found.entries[2].waits == hold_reason(9.0)


def test_a_hold_that_is_no_longer_in_force_does_not_wait(kb, monkeypatch):
    held = _pair(_note("held A"), _note("held B"), **HELD)
    assert _ids(review_list.page()) == [held]
    monkeypatch.setattr(settings, "kb_auto_resolve_newer_gap_days", 30.0)
    assert _ids(review_list.page()) == [], "the nightly pass settles it now"


def test_a_row_brings_every_note_that_it_asks_about(kb):
    old, new = _note("the pump runs at 24 V", trust="verified"), _note("the pump runs at 12 V")
    _pair(old, new)
    twin = _note("the relay is active low", project="globex")
    copy = _note("relay: active low")
    triage = {"action": "reject_duplicate", "dup_of": twin}
    queue_review(copy, "unverified_extraction", {"triage": triage})
    text = _note("a better text")
    queue_review(text, "web_contribution", {"proposed_supersede": old, "supersede_reason": "new"})

    proposal, duplicate, pair = review_list.page("all").entries
    assert _titles(pair) == [("A", "the pump runs at 24 V"), ("B", "the pump runs at 12 V")]
    assert _titles(duplicate) == [
        ("", "relay: active low"),
        ("duplicate of", "the relay is active low"),
    ]
    assert _titles(proposal) == [("", "a better text"), ("would replace", "the pump runs at 24 V")]
    a = pair.notes[0]
    assert (a.item_id, a.project, a.trust, a.status) == (old, "acme", "verified", "active")
    assert a.says == "the pump runs at 24 V says so"
    assert duplicate.notes[1].project == "globex"


def test_the_pages_hold_every_row_once(kb):
    rows = [_machine_note(f"note {n}") for n in range(5)]
    seen, before = [], None
    for left in (True, True, False):
        found = review_list.page("unverified_extraction", before=before, limit=2)
        assert found.open["unverified_extraction"] == 5, "the number does not shrink on the way"
        seen, before = seen + _ids(found), found.before
        assert (before is not None) is left
    assert seen == rows[::-1]
    assert len(_ids(review_list.page("all", limit=0))) == 1
    assert len(_ids(review_list.page("all", limit=10_000))) == 5


def test_one_project_and_one_kind(kb):
    mine = _machine_note("of acme")
    other = _machine_note("of globex", project="globex")
    pair = _pair(_note("A"), _note("B"))
    assert _ids(review_list.page("all", "acme")) == [pair, mine]
    assert _ids(review_list.page("all", "globex")) == [other]
    assert review_list.page("all", "globex").open["contradiction"] == 0
    assert _ids(review_list.page("contradiction")) == [pair]
    with pytest.raises(InvalidOperation, match="show must be one of waiting, "):
        review_list.page("everything")


def test_a_long_text_is_cut_at_a_word_and_a_secret_before_the_cut(kb):
    head = "word " * 74  # the token begins before the cut and ends behind it
    with_secret, long = _note("holds a token", "b"), _note("long", "words " * 200)
    with transaction() as conn:  # as an item from before that rule still holds it
        conn.execute(
            "UPDATE items SET body = %s WHERE id = %s", (f"{head}ghp_{'0' * 36} end", with_secret)
        )
    _pair(with_secret, long)
    a, b = review_list.page("contradiction").entries[0].notes
    assert a.says == f"{head}[HIDDEN:github_token] end"
    assert b.says == "words " * 66 + "…"


def test_a_reviewer_sees_no_note_of_a_project_that_they_cannot_read(kb):
    mine, hidden = _note("mine"), _note("THE HIDDEN TITLE", "HIDDEN TEXT", project="nda")
    pair = _pair(mine, hidden)
    _machine_note("hidden row", project="nda")
    triage = {"action": "reject_duplicate", "dup_of": hidden}
    row = queue_review(_note("copy"), "unverified_extraction", {"triage": triage})
    principals.create_principal("rev", kind="token", role="reviewer")
    principals.grant("rev", "acme", rw=True)
    with scope.use_principal(principals.resolve_name("rev")):
        found = review_list.page("all")
    assert _ids(found) == [row, pair]
    assert found.open["all"] == 2
    assert [_titles(e) for e in found.entries] == [[("", "copy")], [("", "mine")]]
    assert "HIDDEN" not in found.model_dump_json()


def test_a_command_that_needs_them_all_gets_them_all(kb):
    rows = [_machine_note(f"note {n}") for n in range(3)]
    pair = _pair(_note("A"), _note("B"))
    assert [e.queue_id for e in list_open_review()] == [*rows, pair]
    assert [e.queue_id for e in list_open_review(reason="contradiction")] == [pair]


# --- the four places ----------------------------------------------------------------------


def test_the_command_line(kb):
    from kbcli.main import app

    _machine_note("a note that triage judges")
    first = _pair(_note("the pump runs at 24 V"), _note("the pump runs at 12 V"))
    second = _pair(_note("X"), _note("Y"))

    def listed(*how: str) -> str:
        result = CliRunner().invoke(app, ["review", "list", *how])
        assert result.exit_code == 0, result.output
        return result.output

    assert listed() == (
        "nothing open here\n"
        "(0 of 0 shown. Open rows: unverified_extraction 1, contradiction 2, all 3)\n"
    )
    text = listed("--show", "contradiction", "--limit", "1")
    assert text.startswith(f"[{second}] contradiction") and f"[{first}]" not in text
    assert f"(1 of 2 shown; next page: before={second}. Open rows: " in text
    text = listed("--show", "contradiction", "--before", str(second))
    assert "\n    A: item " in text and "\n    B: item " in text
    assert "the pump runs at 12 V — the pump runs at 12 V says so" in text
    result = CliRunner().invoke(app, ["review", "list", "--show", "nonsense"])
    assert result.exit_code == 1 and "show must be one of" in result.output


def test_the_tool(kb):
    from kbmcp.server import mcp

    def call(**how) -> str:
        async def run():
            async with Client(mcp) as c:
                return (await c.call_tool("kb_review_list", how)).content[0].text

        return asyncio.run(run())

    rows = [_machine_note(f"note {n}") for n in range(3)]
    assert call().startswith("nothing open here\n(0 of 0 shown. Open rows: ")
    text = call(show="unverified_extraction", limit=2)
    assert f"next page: before={rows[1]}" in text
    assert f"[{rows[0]}]" in call(show="unverified_extraction", before=rows[1])
    assert call(show="all", project="globex").startswith("nothing open here")
    assert "note 2 says so" in text, "the text of the note, without another call"


def test_rest(kb, monkeypatch):
    from kbrest.server import build_app

    monkeypatch.setattr(settings, "kb_token", TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    client = TestClient(build_app(), headers={"Authorization": f"Bearer {TOKEN}"})
    rows = [_machine_note(f"note {n}") for n in range(2)]
    assert client.get("/api/review").json()["entries"] == []
    asked = {"show": "unverified_extraction", "limit": 1}
    got = client.get("/api/review", params=asked).json()
    assert [e["queue_id"] for e in got["entries"]] == [rows[1]] and got["before"] == rows[1]
    assert client.get("/api/review", params={"show": "nonsense"}).status_code == 400


# --- the web page -------------------------------------------------------------------------


@pytest.fixture()
def owner(kb, monkeypatch):
    from kbweb.server import build_app

    monkeypatch.setattr(settings, "kb_token", TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    client = TestClient(build_app(), base_url="https://testserver", follow_redirects=False)
    client.post("/login", data={"token": TOKEN})
    return client


def _tabs(page: str) -> list[str]:
    return re.findall(r'<a class="tag[^"]*" href="/review[^"]*">([^<]+)</a>', page)


def test_the_page_opens_with_what_waits(owner):
    _machine_note("a note that triage judges")
    _pair(_note("held A", "<b>text of A</b>"), _note("held B", "text of B"), **HELD)
    page = owner.get("/review").text
    assert _tabs(page) == ["waits for you 1", "contradictions 1", "machine notes 1", "everything 2"]
    assert "&lt;b&gt;text of A&lt;/b&gt;" in page and "text of B" in page
    assert f"<strong>Waits for you:</strong> {hold_reason(9.0)}" in page
    assert ">archive A</button>" in page and ">both can stay</button>" in page
    assert "a note that triage judges" not in page
    assert "a note that triage judges" in owner.get("/review?show=unverified_extraction").text
    assert "Nothing open here" in owner.get("/review?project=globex").text


def test_what_a_strong_model_would_confirm_has_a_tab_of_its_own(owner):
    best = _machine_note("the best one")
    _machine_note("a plain one")
    tabs = ["waits for you 0", "machine notes 2", "everything 2"]
    assert _tabs(owner.get("/review").text) == tabs
    mark = {"confirm": {"by": "sonnet", "why": "nothing else says it", "batch": "7f3a12"}}
    with transaction() as conn:
        conn.execute(
            "UPDATE review_queue SET detail = detail || %s WHERE id = %s", (Jsonb(mark), best)
        )
    tabs.insert(2, "worth a yes 1")
    assert _tabs(owner.get("/review").text) == tabs
    page = owner.get("/review?show=confirm").text
    assert "the best one" in page and "a plain one" not in page


def test_a_suggestion_names_the_notes_as_the_page_does(owner):
    a, b = _note("old"), _note("new")
    _pair(a, b, suggested_resolution={"keep": b, "retire": a, "rule": "margin"})
    page = " ".join(owner.get("/review?show=contradiction").text.split())
    assert f'keep <a href="/item/{b}">B</a>, retire <a href="/item/{a}">A</a>' in page
    _pair(a, b, suggested_resolution={"keep": 77, "retire": a, "rule": "margin"})
    page = " ".join(owner.get("/review?show=contradiction").text.split())
    assert 'keep <a href="/item/77">item 77</a>' in page


def test_the_page_never_holds_more_than_fifty_rows(owner):
    rows = [_machine_note(f"note {n}") for n in range(review_list.PAGE + 1)]
    page = owner.get("/review?show=all").text
    assert page.count('action="/resolve/') == 50
    assert f'<a href="/review?show=all&amp;before={rows[1]}">older rows</a>' in page
    last = owner.get(f"/review?show=all&before={rows[1]}").text
    assert last.count('action="/resolve/') == 1 and "older rows" not in last


def test_a_decision_leads_back_to_the_same_list(owner):
    rows = [_machine_note(f"note {n}") for n in range(2)]
    page = owner.get(f"/review?show=all&project=acme&before={rows[1] + 1}").text
    fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', page))
    assert {k: v for k, v in fields.items() if k != "csrf"} == {
        "show": "all",
        "project": "acme",
        "before": str(rows[1] + 1),
    }
    r = owner.post(f"/resolve/{rows[1]}", data={**fields, "action": "dismiss"})
    assert r.headers["location"] == f"/review?show=all&project=acme&before={rows[1] + 1}"
    forged = {**fields, "show": "//evil.example/", "project": "a&b\r\nX: y", "before": "1"}
    r = owner.post(f"/resolve/{rows[0]}", data={**forged, "action": "dismiss"})
    assert r.headers["location"] == (
        "/review?show=%2F%2Fevil.example%2F&project=a%26b%0D%0AX%3A+y&before=1"
    )
    assert owner.get(r.headers["location"]).status_code == 200


@pytest.mark.parametrize("before", ["x", "-1", "9" * 30, "²", ""])
def test_a_page_number_from_nowhere_is_the_first_page(owner, before):
    _machine_note("still there")
    assert "still there" in owner.get("/review", params={"show": "all", "before": before}).text


# --- the pushes -----------------------------------------------------------------------------


def test_a_tap_on_the_morning_push_opens_status(monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "kb_notify_url", "https://ntfy.example")
    monkeypatch.setattr(settings, "kb_notify_topic", "kb-nightly")
    answer = httpx.Response(200, request=httpx.Request("POST", "https://ntfy.example"))
    monkeypatch.setattr(httpx, "post", lambda url, **kw: sent.append(kw["headers"]) or answer)
    monkeypatch.setattr(settings, "kb_web_public_url", "https://kb.example/")
    assert digest.push_run_digest({"cohort_jobs_read": 1})
    assert sent[-1]["Click"] == "https://kb.example/status"
    assert notify.push_digest(["drained: 1"]) and "Click" not in sent[-1]
    monkeypatch.setattr(settings, "kb_web_public_url", "")
    assert digest.push_run_digest({"cohort_jobs_read": 1}) and "Click" not in sent[-1]
