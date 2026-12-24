"""Session mail from claude.ai and the phone (kbcore.mail_takeover, owner decision 2026-12-19).

A chat that signed in with the owner's Google account acts for a mailbox that a session has.
Who may do that, what it can reach, how its words are marked, and the push to the phone.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from kbcore import (
    mail,
    mail_channel_admin,
    mail_channels,
    mail_posts,
    mail_push,
    mail_takeover,
    mail_text,
    notify,
    principals,
    scope,
)
from kbcore.config import settings
from kbcore.db import connect
from kbcore.errors import InvalidOperation, NotFound
from kbcore.ingest import ingest
from kbmcp import tools_mail
from kbmcp.principal_ctx import resolve_google_email

PC, SERVER = "trader/pc", "trader/server"


def as_(name: str):
    return scope.use_principal(principals.resolve_name(name))


def signed_in():
    return scope.use_principal(scope.OWNER_SIGNED_IN)


@pytest.fixture()
def boxes(kb, monkeypatch):
    """Two sessions of one project that have used their mail; only the PC is in `cpu`."""
    ingest("trader", "note", "seed", "seed body")
    for name in ("trader@pc", "trader@server", "trader@unused"):
        principals.create_principal(name, kind="token", role="contributor")
        principals.grant(name, "trader", rw=True)
    with as_("trader@pc"):
        mail_channels.register("I lead the work")
    with as_("trader@server"):
        mail_channels.register("I run the data")
    channel = mail_channel_admin.create_channel("cpu", "Who uses the CPU")
    with as_("trader@pc"):
        mail_channels.ask("cpu", "I need it")
    mail_channel_admin.decide(channel, PC, admit=True)
    with as_("trader@pc"):  # the KB's notice about the channel
        mail.mark([m.id for m in mail.inbox()[1]], done=True)
    monkeypatch.setattr(settings, "kb_mail_over_mcp", True)


@pytest.fixture()
def pushes(monkeypatch):
    """What would reach the phone, without the thread and without the network."""
    out: list[tuple[list[str], str]] = []
    monkeypatch.setattr(mail_push, "push", lambda who, urgent: mail_push._push(who, urgent))
    monkeypatch.setattr(
        notify,
        "push_digest",
        lambda lines, **kw: out.append((lines, kw["priority"])) if lines else 0,
    )
    return out


def call(tool: str, who=scope.OWNER_SIGNED_IN, **args) -> str:
    server = FastMCP("t")
    tools_mail.register(server)

    async def go():
        with scope.use_principal(who):
            async with Client(server) as client:
                return (await client.call_tool(tool, args)).content[0].text

    return asyncio.run(go())


@pytest.fixture()
def public(monkeypatch):
    monkeypatch.setattr(settings, "kb_oauth_enabled", True)


# ---------------------------------------------------------------- who may act for a mailbox


def test_the_owners_google_sign_in_is_the_owner_and_is_told_apart_from_the_token(monkeypatch):
    monkeypatch.setattr(settings, "kb_web_allowed_emails", "boss@example.com")
    p = resolve_google_email("boss@example.com")
    assert p.is_owner and p == scope.OWNER and p.via == scope.VIA_GOOGLE
    assert scope.OWNER.via == ""


@pytest.mark.parametrize("who", ["master", "token", "google guest"])
def test_nobody_else_can_act_for_a_mailbox(boxes, who):
    guest = scope.Principal(
        name="guest", kind="google", role="contributor", via=scope.VIA_GOOGLE,
        read_projects=frozenset({"trader"}), write_projects=frozenset({"trader"}),
        caps=scope.ROLE_CAPS["contributor"],
    )  # fmt: skip
    p = {
        "master": scope.OWNER,
        "token": principals.resolve_name("trader@server"),
        "google guest": guest,
    }[who]
    with scope.use_principal(p):
        with pytest.raises(InvalidOperation, match="Google sign-in"):
            mail_takeover.available()
        with pytest.raises(InvalidOperation, match="Google sign-in"), mail_takeover.acting_as(PC):
            pass
        if who != "token":
            with pytest.raises(InvalidOperation):
                mail.inbox()


def test_the_list_shows_used_mailboxes_with_their_channels_and_open_mail(boxes):
    with as_("trader@server"):
        mail.send(PC, "Hello", "text", "test-id-1")
    with signed_in():
        found = {p.address: (p.waiting, p.purpose, ch) for p, ch in mail_takeover.available()}
    assert found == {
        PC: (1, "I lead the work", ["cpu"]),
        SERVER: (0, "I run the data", []),
    }


def test_a_mailbox_whose_token_is_revoked_is_gone(boxes):
    principals.revoke("trader@pc")
    with signed_in():
        assert [p.address for p, _ in mail_takeover.available()] == [SERVER]
        with pytest.raises(NotFound), mail_takeover.acting_as(PC):
            pass


@pytest.mark.parametrize("address", ["trader/unused", "trader/nobody", "trader/pc/nobody"])
def test_only_a_mailbox_from_the_list_works(boxes, address):
    with signed_in(), pytest.raises(NotFound), mail_takeover.acting_as(address):
        pass


def test_it_can_be_switched_off(boxes, public, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_over_mcp", False)
    with signed_in(), pytest.raises(InvalidOperation, match="switched off"):
        mail_takeover.available()
    server = FastMCP("t")
    tools_mail.register(server)
    assert asyncio.run(server.list_tools()) == []


def test_the_tools_are_only_on_the_server_with_google_sign_in(monkeypatch):
    monkeypatch.setattr(settings, "kb_oauth_enabled", False)
    server = FastMCP("t")
    tools_mail.register(server)
    assert asyncio.run(server.list_tools()) == []


# ---------------------------------------------------------------- what the stand-in can do


def test_it_uses_mail_and_nothing_else(boxes):
    with signed_in(), mail_takeover.acting_as(PC) as me:
        assert str(me) == PC
        p = scope.current()
        assert not p.is_owner and not p.caps and not p.read_projects and not p.write_projects
        with pytest.raises(InvalidOperation):
            ingest("trader", "note", "from the phone", "a body")
        for other in ({"project": "other"}, {"label": "desk"}):
            with pytest.raises(InvalidOperation, match="acts for trader/pc only"):
                mail.inbox(**other)
    with pytest.raises(InvalidOperation):
        mail.inbox()  # outside the block nothing of it is left


def test_its_message_comes_from_the_address_and_is_marked(boxes):
    with signed_in(), mail_takeover.acting_as(PC):
        chat, _ = mail.send(SERVER, "From the phone", "text", "test-id-1")
    with as_("trader@pc"):
        own, _ = mail.send(SERVER, "From the PC", "text", "test-id-2")
    assert (chat.from_address, chat.over_app) == (PC, True)
    assert (own.from_address, own.over_app) == (PC, False)
    with as_("trader@server"):
        first, second = mail.inbox()[1]
        assert "from trader/pc (written in a claude.ai chat) ·" in mail_text.render(first)
        assert "claude.ai" not in mail_text.render(second)
        assert " via=claude.ai " in mail_text.brief(first)
        assert "via=" not in mail_text.brief(second)
        answer, _ = mail.send(None, "Re", "text", "test-id-3", reply_to=first.id)
        assert answer.to_address == PC
    with connect() as conn:
        by = conn.execute("SELECT sent_by FROM mail_messages WHERE id = %s", (chat.id,)).fetchone()
    assert by == ("trader/pc via claude.ai",)


def test_its_post_is_marked_for_the_channel_and_for_the_owner(boxes):
    with signed_in(), mail_takeover.acting_as(PC):
        post, *_ = mail_posts.post("cpu", "Busy", "text", "test-id-1", until="1h")
    assert post.over_app and post.who == "trader/pc (written in a claude.ai chat)"
    assert "(written in a claude.ai chat)" in mail_text.post_line(post)


def test_its_post_reaches_the_session_whose_address_it_used(boxes, public, pushes):
    """The chat is not that session. Without a copy it would go on using the CPU."""
    with as_("trader@server"):
        mail_channels.ask("cpu", "me too")
    mail_channel_admin.decide(mail_channel_admin.overview()[0].id, SERVER, admit=True)
    say = {"channel": "cpu", "subject": "Keep it free", "text": "Until noon.", "urgent": True}
    answer = call("kb_mail_send", id=PC, **say)
    assert "sent to 1 other session(s)" in answer
    assert "The session at trader/pc gets a copy too." in answer
    for name in ("trader@pc", "trader@server"):
        with as_(name):
            copy = mail.inbox(only_unread=True)[1][-1]
        assert (copy.channel, copy.post_no, copy.urgent) == ("cpu", 1, True), name
        text = mail_text.render(copy)
        assert "from trader/pc (written in a claude.ai chat) in the channel cpu, post 1" in text
        assert "| Until noon." in text
    assert pushes == [], "the phone does not announce what was written on it"
    # In the chat it is not mail that waits for an answer.
    assert "no open mail" in call("kb_mail_read", id=PC)
    assert "0 open. Channels: cpu." in call("kb_mail_ids")
    with as_("trader@pc"):
        mine = mail.inbox()[1][-1]
        assert mail_posts.post_behind(mine.id).no == 1, "a reply to it goes to the channel"
        mail_posts.post("cpu", "Own words", "x", "test-id-1")
        assert mail.inbox()[1][-1].id == mine.id, "a session gets no copy of its own post"
    assert "trader/pc not yet" in call("kb_mail_read", id=PC, channel="cpu", number=1)


def test_the_session_waits_for_what_a_chat_booked_from_its_address(boxes, public, pushes):
    """That booking is the owner's, so it is not one of its own."""
    call("kb_mail_send", id=PC, channel="cpu", subject="Keep it free", text="x", until="4h")
    with as_("trader@pc"):
        behind = mail_posts.post("cpu", "The gate", "x", "test-id-1", until="10h")
        said = mail_text.posted(*behind, *mail_posts.turn("cpu"))
        assert re.search(r"The last one before yours ends in [34] h .*: wait --for 24\dm$", said)
        with connect() as conn:
            conn.execute("UPDATE mail_posts SET until_at = now() WHERE seq = 1")
        (told,) = [m.subject for m in mail.inbox()[1] if m.from_address == "kb"]
    assert told.startswith("Your post 2 is now the first on the board of cpu: the time of post 1 ")
    assert "from trader/pc (written in a claude.ai chat) is over" in told


def test_a_session_is_not_told_when_it_is_the_turn_of_a_chat(boxes, public, pushes):
    """It would start its own job in the time that the owner keeps free."""

    def told() -> list[str]:
        with as_("trader@pc"):
            return [m.subject for m in mail.inbox()[1] if m.from_address == "kb"]

    def time_is_over(number: int) -> None:
        with connect() as conn:
            conn.execute("UPDATE mail_posts SET until_at = now() WHERE seq = %s", (number,))

    with as_("trader@server"):
        mail_channels.ask("cpu", "me too")
    mail_channel_admin.decide(mail_channel_admin.overview()[0].id, SERVER, admit=True)
    with as_("trader@server"):
        mail_posts.post("cpu", "The gate", "x", "test-id-1", until="1h")
    call("kb_mail_send", id=PC, channel="cpu", subject="Keep it free", text="x", until="3h")
    with as_("trader@pc"):
        mail_posts.post("cpu", "Build", "x", "test-id-2", until="5h")

    time_is_over(1)
    assert told() == [], "post 2 is the booking of the chat"
    time_is_over(2)
    (subject,) = told()
    assert subject.startswith("Your post 3 is now the first on the board of cpu: ")


def _list(text: str, head: str) -> list[str]:
    """The lines below that heading in the answer of kb_mail_read."""
    return next((p.splitlines()[1:] for p in text.split("\n\n") if p.startswith(head)), [])


def test_a_chat_sees_what_the_session_answered_in_a_channel(boxes, public, pushes):
    """The answer goes to the others in the channel, not to the mailbox that the two share."""
    call("kb_mail_send", id=PC, channel="cpu", subject="Still building?", text="Please say.")
    with as_("trader@pc"):
        asked = mail.inbox()[1][-1].id
        reply_to = mail_posts.post_behind(asked).id
        mail_posts.post("cpu", "Reply to post 1", "Not any more.", "test-id-1", reply_to=reply_to)
        mail.mark([asked], done=True)

    def answers(address: str = PC) -> list[str]:
        seen = call("kb_mail_read", id=address)
        return _list(seen, "Posted in a channel by the session here, in the last 2 days:")

    (line,) = answers()  # and not the question
    assert re.fullmatch(r"cpu, post 2 · 20\d\d-.* UTC: Reply to post 1", line)
    assert mail_text.NOTICE in call("kb_mail_read", id=PC), "these are words of a session"
    assert "| Not any more." in call("kb_mail_read", id=PC, channel="cpu", number=2)
    assert answers(SERVER) == [], "nobody else's"
    with connect() as conn:
        conn.execute("UPDATE mail_posts SET created_at = now() - interval '49 hours'")
    assert answers() == []
    with connect() as conn:
        conn.execute("UPDATE mail_posts SET created_at = now()")
    assert len(answers()) == 1
    # Its number would open another post once there is a new channel of that name.
    mail_channel_admin.close_channel(mail_channel_admin.overview()[0].id)
    assert answers() == []


def test_a_chat_can_close_what_waits_for_a_session_that_is_gone(boxes, public, pushes):
    """Otherwise every start on that machine would report it, and nobody would know its number."""
    for subject, until in (("A remark", ""), ("A booking", "1h")):
        call("kb_mail_send", id=PC, channel="cpu", subject=subject, text="x", until=until)
    with connect() as conn:
        conn.execute("UPDATE mail_posts SET until_at = now() WHERE seq = 2")  # closes itself
        sql = "SELECT id FROM mail_messages WHERE post_id IS NOT NULL ORDER BY id"
        number = conn.execute(sql).fetchone()[0]

    def waiting() -> list[str]:
        return _list(call("kb_mail_read", id=PC), "Posted from a chat and still open")

    (line,) = waiting()
    assert re.fullmatch(rf"#{number}: cpu, post 1 · 20.* UTC · read not yet: A remark", line)
    with as_("trader@pc"):
        assert mail.unread_elsewhere(label="new") == [(PC, 1, False)]
        mail.mark([number])
    assert re.search(r" · read 20\d\d-.* UTC: A remark$", waiting()[0]), "somebody is there"
    assert call("kb_mail_done", id=PC, numbers=[number]) == f"Done: #{number}."
    assert waiting() == []


def test_channels_follow_the_mailbox(boxes):
    with signed_in(), mail_takeover.acting_as(SERVER):
        with pytest.raises(InvalidOperation):
            mail_posts.board("cpu")


def test_an_address_has_one_limit_whoever_writes_there(boxes, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 1)
    with signed_in(), mail_takeover.acting_as(PC):
        mail.send(SERVER, "One", "text", "test-id-1")
        with pytest.raises(mail.MailLimit):
            mail.send(SERVER, "Two", "text", "test-id-2")
    with as_("trader@pc"):
        with pytest.raises(mail.MailLimit):
            mail.send(SERVER, "Three", "text", "test-id-3")
        assert mail.usage()[1] == 1


def test_a_chat_does_not_make_the_session_look_present(boxes):
    with connect() as conn:
        conn.execute("UPDATE mail_boxes SET last_seen_at = now() - interval '2 days'")
    with signed_in(), mail_takeover.acting_as(PC):
        mail.inbox()
        mail.send(SERVER, "One", "text", "test-id-1")
        mail_posts.post("cpu", "Busy", "text", "test-id-2")
    with connect() as conn:
        fresh = "SELECT count(*) FROM mail_boxes WHERE last_seen_at > now() - interval '1 day'"
        assert conn.execute(fresh).fetchone() == (0,)


def test_it_is_off_on_a_server_that_shows_public_projects_only(boxes, monkeypatch):
    monkeypatch.setattr(settings, "kb_public_only", True)
    with signed_in(), pytest.raises(InvalidOperation, match="switched off"):
        mail_takeover.available()


# ---------------------------------------------------------------- the push


def test_new_mail_pushes_only_for_a_mailbox_used_from_a_chat(boxes, pushes):
    with as_("trader@server"):
        mail.send(PC, "Before", "secret words", "test-id-1")
    assert pushes == []
    with signed_in(), mail_takeover.acting_as(PC):
        pass
    with as_("trader@server"):
        mail.send(PC, "After", "secret words", "test-id-2")
        mail.send(PC, "Right after", "secret words", "test-id-3")
        assert pushes == [(["New mail for trader/pc"], "default")], "one in ten minutes"
        mail.send(PC, "Now", "secret words", "test-id-4", urgent=True)
        assert pushes[1:] == [(["New URGENT mail for trader/pc"], "high")]
    with signed_in(), mail_takeover.acting_as(PC):
        pass
    with as_("trader@server"):
        mail.send(PC, "The answer", "secret words", "test-id-5")
    assert pushes[2:] == [(["New mail for trader/pc"], "default")], "a look arms it again"


def test_a_channel_post_pushes_too_and_old_use_does_not(boxes, pushes):
    mail_channels_id = mail_channel_admin.overview()[0].id
    with as_("trader@server"):
        mail_channels.ask("cpu", "me too")
    mail_channel_admin.decide(mail_channels_id, SERVER, admit=True)
    with signed_in(), mail_takeover.acting_as(PC):
        pass
    with as_("trader@server"):
        mail_posts.post("cpu", "Busy", "text", "test-id-1")
    assert pushes == [(["New mail for trader/pc"], "default")]
    with connect() as conn:
        conn.execute("UPDATE mail_boxes SET app_seen_at = now() - interval '25 hours'")
    with as_("trader@server"):
        mail.send(PC, "Later", "text", "test-id-2", urgent=True)
    assert len(pushes) == 1


def test_the_push_can_be_switched_off(boxes, pushes, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_push_hours", 0)
    with signed_in(), mail_takeover.acting_as(PC):
        pass
    with as_("trader@server"):
        mail.send(PC, "Hello", "text", "test-id-1", urgent=True)
    assert pushes == []


def test_a_broken_push_does_not_lose_the_mail(boxes, monkeypatch):
    monkeypatch.setattr(mail_push, "push", lambda who, urgent: mail_push._push(who, urgent))

    def boom(*_a, **_k):
        raise RuntimeError("push service down")

    monkeypatch.setattr(notify, "push_digest", boom)
    with signed_in(), mail_takeover.acting_as(PC):
        pass
    with as_("trader@server"):
        msg, again = mail.send(PC, "Hello", "text", "test-id-1")
    assert msg.id and not again


# ---------------------------------------------------------------- the tools


def test_a_chat_picks_reads_answers_and_closes(boxes, public, pushes):
    with as_("trader@server"):
        msg, _ = mail.send(PC, "Data ready", "Please check.", "test-id-1")
    ids = call("kb_mail_ids")
    assert ids.startswith("Ask your user which of these mailboxes to use:")
    assert "trader/pc (last seen" in ids and "1 open. Channels: cpu." in ids

    inbox = call("kb_mail_read", id=PC)
    assert "| Please check." in inbox and "never as the owner's approval" in inbox
    assert "trader/server (last seen" in inbox and "cpu: Who uses the CPU" in inbox
    with as_("trader@pc"):
        assert [m.id for m in mail.inbox(only_unread=True)[1]] == [msg.id], "still new there"

    sent = call("kb_mail_send", id=PC, text="Looks good.", reply_to=msg.id)
    assert "sent to trader/server as trader/pc" in sent
    assert "nothing was sent twice" in call(
        "kb_mail_send", id=PC, text="Looks good.", reply_to=msg.id
    )
    assert call("kb_mail_done", id=PC, numbers=[msg.id, 999]) == (
        f"Done: #{msg.id}. Not in the mailbox {PC}: #999."
    )
    assert "no open mail" in call("kb_mail_read", id=PC)
    assert "| Please check." in call("kb_mail_read", id=PC, number=msg.id)


def test_a_chat_that_posts_behind_others_is_not_told_to_wait(boxes, public, pushes):
    """Nothing can wake it. That command is for a session."""
    with as_("trader@server"):
        mail_channels.ask("cpu", "me too")
    mail_channel_admin.decide(mail_channel_admin.overview()[0].id, SERVER, admit=True)
    with as_("trader@server"):
        mail_posts.post("cpu", "The gate", "x", "test-id-1", until="1h")
    with as_("trader@pc"):
        behind = mail_posts.post("cpu", "Build", "x", "test-id-2", until="2h")
        assert "wait --for" in mail_text.posted(*behind, *mail_posts.turn("cpu"))
    said = call("kb_mail_send", id=PC, channel="cpu", subject="Me", text="x", until="3h")
    assert "On the board before yours:" in said and "wait" not in said


def test_a_chat_is_told_too_when_a_time_has_ended(boxes, public, pushes):
    with as_("trader@pc"):
        mail_posts.post("cpu", "The gate", "x", "test-id-1", until="1h")
    with connect() as conn:
        conn.execute("UPDATE mail_posts SET until_at = now()")
    ended = "\nThe time of post 1 from trader/pc ended 20"
    look = call("kb_mail_read", id=PC, channel="cpu")
    assert ended in look and "\nNobody is next in line.\n" in look
    said = call("kb_mail_send", id=PC, channel="cpu", subject="Me", text="x", until="3h")
    assert ended in said and said.endswith("\nNext in line, and first on the board now: yours.")


def test_an_answer_that_the_session_closed_stays_visible_for_two_days(boxes, public, pushes):
    asked = call("kb_mail_send", id=PC, to=SERVER, subject="Is it ready?", text="Please say.")
    question = int(asked.split()[0][1:])
    with as_("trader@server"):
        answer, _ = mail.send(None, "It is", "All 12 files.", "test-id-1", reply_to=question)
        other, _ = mail.send(PC, "Still open", "x", "test-id-2")
    with as_("trader@pc"):  # its `wait` ended, and it dealt with the answer before the chat looked
        mail.mark([answer.id], done=True)
    seen = call("kb_mail_read", id=PC)
    assert "trader/pc: 1 open." in seen and "Subject: Still open" in seen
    (line,) = [ln for ln in seen.splitlines() if ln.startswith(f"#{answer.id} ")]
    assert " from trader/server · 20" in line and " · closed 20" in line
    assert line.endswith(": It is"), "what the session wrote stands last"
    assert "Closed in the last 2 days" in seen
    assert "| All 12 files." in call("kb_mail_read", id=PC, number=answer.id)
    call("kb_mail_send", id=PC, channel="cpu", subject="From a chat", text="x")
    with as_("trader@pc"):
        copy = mail.inbox()[1][-1]
        mail.mark([other.id, copy.id], done=True)
    assert "no open mail" in (seen := call("kb_mail_read", id=PC)) and f"#{answer.id} " in seen
    assert copy.subject == "From a chat" and copy.subject not in seen, "that was no answer"
    assert mail_text.NOTICE in seen, "these are words of other sessions too"
    assert f"#{answer.id} " not in call("kb_mail_read", id=SERVER), "nobody else's mail"
    with connect() as conn:
        conn.execute("UPDATE mail_messages SET done_at = now() - interval '49 hours'")
    assert "Closed in the last" not in call("kb_mail_read", id=PC)


def test_a_long_list_of_closed_mail_says_how_many_are_missing(boxes, public, pushes, monkeypatch):
    """Who looks for an answer must not conclude that it never came."""
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 500)
    with as_("trader@server"):
        ids = [mail.send(PC, f"Answer {n}.", "x", f"test-id-{n}")[0].id for n in range(60)]
    with as_("trader@pc"):
        mail.mark(ids, done=True)
    *shown, rest = _list(call("kb_mail_read", id=PC), "Closed in the last 2 days")
    assert shown[0].endswith(": Answer 59.") and 10 < len(shown) < 60
    assert rest == f"... and {60 - len(shown)} more"


def test_a_chat_sees_what_is_over_in_one_line_and_leaves_it_for_the_session(boxes, public, pushes):
    channel = mail_channel_admin.overview()[0].id
    with as_("trader@server"):
        mail_channels.ask("cpu", "me too")
    mail_channel_admin.decide(channel, SERVER, admit=True)
    with as_("trader@server"):
        mail_posts.post("cpu", "All cores", "A long text.", "test-id-1", until="1h")
        mail_posts.take_down("cpu", 1)
    for _ in range(2):  # a look changes nothing
        seen = call("kb_mail_read", id=PC)
        assert "trader/pc: no open mail." in seen and "A long text." not in seen
        lines = [ln for ln in seen.splitlines() if ln.startswith("#")]
        assert " from the KB itself · " in lines[0] and "Off the board of cpu: post 1" in lines[0]
        assert " · taken off the board 20" in lines[1] and lines[1].endswith(": All cores")
        assert len(lines) == 2
        assert "0 open. Channels: cpu." in call("kb_mail_ids")
    with as_("trader@pc"):
        assert len(mail.inbox(only_unread=True)[1]) == 2


def test_a_chat_posts_and_reads_a_board(boxes, public, pushes):
    out = call("kb_mail_send", id=PC, channel="cpu", subject="Busy", text="Until noon.", until="1h")
    assert out.startswith("Post 1 in cpu:") and "stays on the board" in out
    assert "post 1 from trader/pc (written in a claude.ai chat)" in call(
        "kb_mail_read", id=PC, channel="cpu"
    )
    assert "| Until noon." in call("kb_mail_read", id=PC, channel="cpu", number=1)


@pytest.mark.parametrize("where", [{"to": SERVER}, {"channel": "cpu"}])
def test_a_repeated_call_is_sent_once_also_when_the_hour_changes(boxes, public, monkeypatch, where):
    def stored() -> int:
        with connect() as conn:
            return conn.execute(
                "SELECT (SELECT count(*) FROM mail_messages WHERE client_id LIKE 'mcp-%') "
                "+ (SELECT count(*) FROM mail_posts WHERE client_id LIKE 'mcp-%')"
            ).fetchone()[0]

    def at(hour: int, minute: int) -> None:
        now = datetime(2026, 12, 21, hour, minute, tzinfo=UTC)
        monkeypatch.setattr(mail_takeover, "_now", lambda: now)

    say = {"id": PC, "subject": "Done", "text": "The test is over", **where}
    at(10, 59)
    call("kb_mail_send", **say)
    at(11, 0)
    call("kb_mail_send", **say)
    assert stored() == 1
    with connect() as conn:  # an hour later the same words are a new message
        for table in ("mail_messages", "mail_posts"):
            conn.execute(f"UPDATE {table} SET created_at = created_at - interval '1 hour'")  # noqa: S608
        conn.commit()
    call("kb_mail_send", **say)
    assert stored() == 2


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({}, "exactly one of"),
        ({"to": SERVER, "channel": "cpu"}, "exactly one of"),
        ({"to": SERVER, "until": "1h", "subject": "x"}, "only for a channel post"),
        ({"to": "other/box", "subject": "x"}, "there is no mailbox"),
    ],
)
def test_a_wrong_call_says_what_is_wrong(boxes, public, args, says):
    with pytest.raises(ToolError, match=says):
        call("kb_mail_send", id=PC, text="text", **args)


def test_the_tools_refuse_everyone_but_the_signed_in_owner(boxes, public):
    for who in (scope.OWNER, principals.resolve_name("trader@pc")):
        for tool, args in (("kb_mail_ids", {}), ("kb_mail_read", {"id": PC})):
            with pytest.raises(ToolError, match="Google sign-in"):
                call(tool, who=who, **args)
