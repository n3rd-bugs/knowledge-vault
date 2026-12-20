"""Session mail from claude.ai and the phone (kbcore.mail_takeover, owner decision 2026-12-19).

A chat that signed in with the owner's Google account acts for a mailbox that a session has.
Who may do that, what it can reach, how its words are marked, and the push to the phone.
"""

from __future__ import annotations

import asyncio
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
