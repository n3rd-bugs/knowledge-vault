"""After a compaction a session is asked to save what will last (kbcore.save_request).

The start hook reports the compaction and asks for the start text at the same moment. Both are
tested as calls and over HTTP, and at the end as the real hook sends them.
"""

from __future__ import annotations

import time

import pytest
from starlette.testclient import TestClient

from kbcore import mail_channel_admin, principals, recall, save_request, tool_calls
from kbcore.config import settings
from kbcore.ingest import ingest
from kbrest import mail_note
from tests.test_session_mail import _token, as_
from tests.test_session_mail_client import app, pc, server, srv  # noqa: F401 — fixtures
from tests.test_session_mail_note import _start

pytestmark = pytest.mark.usefixtures("kb")

ASKED = (
    "[KB] This session was just compacted. Before you go on, save up to three things from it that "
    "will still matter in a month and that you have not saved yet: a decision with its reason, a "
    "trap, the cause of a bug with its fix.\n"
    "One kb_save each, with your project; kb_supersede where an older note is wrong now. If "
    "nothing will last, save nothing."
)


class Clock:
    """It stands still until a test moves it."""

    now = 1_000_000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> Clock:
    monkeypatch.setattr(save_request, "time", clock := Clock())
    monkeypatch.setattr(save_request, "_sessions", save_request._Sessions())
    monkeypatch.setattr(settings, "kb_save_request_projects", " Acme , globex")
    return clock


@pytest.fixture()
def tokens(kb) -> None:
    for project in ("acme", "globex", "initech"):
        ingest(project, "note", "seed", f"seed body of {project}")
    for name in ("acme@pc", "acme@server", "globex@pc", "initech@pc"):
        _token(name, name.split("@")[0])


def _compacted(project: str = "acme", session: str = "s-1") -> None:
    """What the hook of the machine ``pc`` reports."""
    with as_(f"{project}@pc"):
        assert recall.recall("reset", project=project, session=session) == recall.Recalled()


def _lines(project: str = "acme", machine: str = "pc") -> str:
    with as_(f"{project}@{machine}"):
        return save_request.lines(project)


def _counted() -> dict[str, tuple[int, int]]:
    return {use.tool: (use.calls, use.errors) for use in tool_calls.usage()}


def test_a_session_that_was_just_compacted_is_asked(tokens):
    assert _lines() == "", "a plain start, or a resume"
    _compacted()
    assert _lines() == ASKED
    assert _lines() == "", "this start is another session"
    assert _counted() == {"save_request:acme": (1, 0)}


def test_who_is_not_asked(tokens, clock):
    _compacted()
    assert _lines("globex") == "", "another project"
    assert _lines(machine="server") == "", "another token"
    _compacted("initech")
    assert _lines("initech") == "", "the setting does not name it"
    _compacted("globex", session="")
    assert _lines("globex") == "", "nobody knows which session it was"
    clock.now += save_request.SOON_SECONDS + 1
    assert _lines() == "", "too late to be the same start"
    assert _counted() == {}


def test_the_start_text_of_another_project_is_not_the_one_of_this_session(tokens):
    """The master token, and a person's own, can report and ask for any project."""
    recall.recall("reset", project="acme", session="s-1")
    assert save_request.lines("globex") == ""
    assert save_request.lines("acme") == ASKED


def test_the_start_text_has_to_be_asked_for_within_fifteen_seconds(tokens, clock):
    _compacted()
    clock.now += 15
    assert _lines() == ASKED
    _compacted(session="s-2")
    clock.now += 15.1
    assert _lines() == ""


def test_a_token_is_asked_only_where_it_may_write(tokens):
    """Else the text would tell it that the setting names that project, and ask in vain."""
    principals.grant("acme@pc", "globex", rw=False)
    with as_("acme@pc"):
        recall.recall("reset", project="globex", session="s-1")
        assert save_request.lines("globex") == ""
    assert _counted() == {}
    recall.recall("reset", project="globex", session="s-1")
    assert save_request.lines("globex") == ASKED, "the master token may write everywhere"


def test_a_session_is_asked_once_in_six_hours_and_each_one_on_its_own(tokens, clock):
    _compacted()
    assert _lines() == ASKED
    clock.now += 6 * 3600 - 60
    _compacted()
    assert _lines() == ""
    _compacted(session="s-2")
    assert _lines() == ASKED
    clock.now += 120
    _compacted(session="s-2")
    assert _lines() == ""
    _compacted()
    assert _lines() == ASKED
    assert _counted() == {"save_request:acme": (3, 0)}


def test_sessions_that_are_compacted_together_are_all_asked(tokens):
    for session in ("s-1", "s-2", "s-1"):
        _compacted(session=session)
    assert [_lines(), _lines(), _lines()] == [ASKED, ASKED, ""]


def test_with_the_empty_setting_nothing_is_remembered(tokens, monkeypatch):
    monkeypatch.setattr(settings, "kb_save_request_projects", "")
    _compacted()
    assert _lines() == ""
    monkeypatch.setattr(settings, "kb_save_request_projects", "acme")
    assert _lines() == "" and _counted() == {}


def test_a_count_that_fails_does_not_cost_the_request(tokens, monkeypatch, caplog):
    def broken():
        raise RuntimeError("no table")

    monkeypatch.setattr(tool_calls, "transaction", broken)
    _compacted()
    assert _lines() == ASKED
    assert "save_request:acme was not counted" in caplog.text


def test_the_memory_is_bounded(tokens, monkeypatch):
    monkeypatch.setattr(save_request, "MAX_SESSIONS", 3)
    for n in range(5):
        _compacted(session=f"s-{n}")
    assert [bool(_lines()) for _ in range(4)] == [True, True, True, False]
    _compacted(session="s-5")
    assert _lines() == ASKED
    _compacted(session="s-2")
    assert _lines() == ASKED, "the oldest of those that were asked is forgotten"
    _compacted(session="s-4")
    assert _lines() == ""


def test_the_session_is_shown_its_notes_again_as_before(tokens):
    note = ingest("acme", "gotcha", "Gearbox relay", "The gearbox relay stalls when it is cold.")
    prompt = ("prompt", "why does the gearbox relay stall", "acme", "s-1")
    with as_("acme@pc"):
        assert note in recall.recall(*prompt).ids and recall.recall(*prompt).ids == []
    _compacted()
    with as_("acme@pc"):
        assert note in recall.recall(*prompt).ids


# ---------------------------------------------------------------- over HTTP


def test_it_is_the_last_paragraph_of_the_start_text_and_comes_without_mail_too(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "kb_save_request_projects", "trader")
    mail_channel_admin.create_channel("cpu", "Who uses the CPU of the server, and when")
    client = TestClient(app, headers={"Authorization": f"Bearer {_token('trader@pc', 'trader')}"})

    def compacted(session: str) -> None:
        fields = {"event": "reset", "project": "trader", "session": session}
        answer = client.post("/api/recall", data=fields)
        assert (answer.status_code, answer.text) == (200, "\n@kb-recall\n")

    def start_text(**fields: str) -> str:
        answer = client.get("/api/mail/note", params={"project": "trader", **fields})
        assert answer.status_code == 200
        return answer.text.removesuffix("\n@kb-mail\n")

    about_mail = start_text()
    assert about_mail.startswith("[KB mail]")
    assert start_text(session="s-1", source="compact") == about_mail
    compacted("s-1")
    assert start_text(session="s-2", source="startup") == about_mail
    assert start_text(session="s-2", source="compact") == about_mail
    assert start_text(session="s-1", source="resume") == about_mail
    assert _counted() == {}
    assert start_text(session="s-1", source="compact") == f"{about_mail}\n\n{ASKED}"
    assert start_text(session="s-1", source="compact") == about_mail
    assert _counted() == {"save_request:trader": (1, 0)}
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 0)  # mail is switched off
    compacted("s-2")
    assert start_text() == ASKED, "a hook without a session id"
    assert start_text() == ""


# ---------------------------------------------------------------- from the start hook


def test_the_hook_brings_it_after_a_compaction_and_at_no_other_start(pc, srv, monkeypatch):  # noqa: F811
    """The report is sent right behind the request for the start text and overtakes it on the
    way, because that one goes through a script of its own. To be sure, the KB waits for it here."""
    monkeypatch.setattr(settings, "kb_save_request_projects", "trader")
    for path in (*pc.home.glob(".claude/*.env"), *srv.home.glob(".claude/*.env")):
        path.write_bytes(path.read_bytes().replace(b"\r", b""))  # as install.sh writes them
    reported = save_request._sessions._compacted

    def in_the_end(project: str) -> str:
        until = time.monotonic() + 7
        while not reported and time.monotonic() < until:
            time.sleep(0.01)
        return ""

    assert _start(pc, "compact", "other", CLAUDE_CODE_SESSION_ATTENDED="0") == ""
    for source in ("startup", "clear", "resume", "fork"):
        assert "just compacted" not in _start(pc, source)
    reported.clear()
    with monkeypatch.context() as patient:
        patient.setattr(mail_note, "MORE", (in_the_end,))
        for box, session in ((pc, "s-1"), (srv, "s-1"), (pc, "s-2")):
            assert _start(box, "compact", session).endswith(f"\n\n{ASKED}\n\n")
    assert "just compacted" not in _start(pc, "compact"), "not again so soon"
    assert _counted() == {"save_request:trader": (3, 0)}
