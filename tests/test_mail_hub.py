"""The one mailbox that exchanges mail with every project (KB_MAIL_HUB, Amendment A11-8).

It belongs to no session: the owner uses it from claude.ai and the phone. It must reach every
project without a pool, also one that comes later, and must not connect the projects with each
other or give anybody else the same reach.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from kbcore import mail, mail_identity, mail_push, mail_takeover, notify, principals, scope
from kbcore.config import settings
from kbcore.errors import NotFound
from kbcore.ingest import ingest

HUB = "phone/claude-ai"


def _token(name: str) -> None:
    project = name.partition("@")[0]
    ingest(project, "note", "seed", f"a seed body for {project}")
    principals.create_principal(name, kind="token", role="contributor")
    principals.grant(name, project, rw=True)


def as_(name: str):
    return scope.use_principal(principals.resolve_name(name))


def _send(to: str, label: str = "", urgent: bool = False) -> mail.Message:
    return mail.send(to, "Hello", "text", uuid4().hex, label=label, urgent=urgent)[0]


def _used(*names: str) -> None:
    """A session looked at its mail there, as the start hook makes every session do."""
    for name in names:
        with as_(name):
            mail.inbox()


def _listed(label: str = "") -> set[str]:
    return {p.address for p in mail_identity.peers(label=label)[1]}


@pytest.fixture()
def hub(kb, monkeypatch):
    for name in ("trader@pc", "acme@server", "phone@claude-ai"):
        _token(name)
    monkeypatch.setattr(settings, "kb_mail_hub", HUB)


@pytest.fixture()
def pushes(monkeypatch):
    out: list[str] = []
    monkeypatch.setattr(mail_push, "push", lambda who, urgent: mail_push._push(who, urgent))
    monkeypatch.setattr(notify, "push_digest", lambda lines, **_: out.extend(lines))
    return out


def test_it_reaches_every_project_and_they_reach_it_without_a_pool(hub):
    _used("trader@pc", "acme@server")
    with as_("phone@claude-ai"):
        assert _listed() == {"trader/pc", "acme/server"}
        question = _send("trader/pc")
    with as_("trader@pc"):
        assert _listed() == {HUB}
        assert [m.id for m in mail.inbox()[1]] == [question.id]
        answer = mail.send(None, "Re", "Yes.", uuid4().hex, reply_to=question.id)[0]
        assert answer.to_address == HUB
    with as_("acme@server"):
        _send(HUB)


def test_a_project_that_comes_later_is_connected_at_once(hub):
    _token("sungrow@laptop")
    with as_("sungrow@laptop"):
        assert _listed() == {HUB}
        _send(HUB)
        mail.inbox(label="second")  # a session with a name of its own
    with as_("phone@claude-ai"):
        assert {"sungrow/laptop", "sungrow/laptop/second"} <= _listed()
        _send("sungrow/laptop/second")


def test_its_list_leaves_out_who_never_looked_but_it_can_write_there(hub):
    _used("trader@pc")
    with as_("phone@claude-ai"):
        assert _listed() == {"trader/pc"}
        _send("acme/server")
    with as_("acme@server"):
        assert len(mail.inbox()[1]) == 1


def test_it_does_not_connect_the_projects_with_each_other(hub):
    with as_("trader@pc"), pytest.raises(NotFound) as refused:
        _send("acme/server")
    with as_("trader@pc"), pytest.raises(NotFound) as missing:
        _send("no-such-project/server")
    assert str(refused.value).replace("acme", "X") == str(missing.value).replace(
        "no-such-project", "X"
    )


def test_only_that_exact_address_has_the_reach(hub):
    _token("phone@laptop")  # another machine that got a token for the same project
    _used("trader@pc", "acme@server")
    for name, label in (("phone@laptop", ""), ("phone@claude-ai", "x"), ("phone@laptop", "hub")):
        with as_(name):
            assert not _listed(label) & {"trader/pc", "acme/server"}
            with pytest.raises(NotFound):
                _send("trader/pc", label=label)
    with as_("trader@pc"):
        assert _listed() == {HUB}
        for other in ("phone/laptop", "phone/claude-ai/x"):
            with pytest.raises(NotFound):
                _send(other)


@pytest.mark.parametrize("setting", ["", "  ", "phone", "phone/unknown", "phone/claude-ai/x", "/"])
def test_without_a_right_setting_there_is_no_such_mailbox(hub, monkeypatch, setting):
    _used("trader@pc", "phone@claude-ai")
    with as_("phone@claude-ai"):
        mail.inbox(label="x")  # so that the address with a name after it exists too
    monkeypatch.setattr(settings, "kb_mail_hub", setting)
    with as_("trader@pc"):
        assert _listed() == set()
        for to in (HUB, "phone/unknown", "phone/claude-ai/x"):
            with pytest.raises(NotFound):
                _send(to)
    for label in ("", "x"):
        with as_("phone@claude-ai"):
            assert "trader/pc" not in _listed(label)
            with pytest.raises(NotFound):
                _send("trader/pc", label=label)


def test_it_ends_with_its_token(hub):
    principals.revoke("phone@claude-ai")
    with as_("trader@pc"):
        assert _listed() == set()
        with pytest.raises(NotFound):
            _send(HUB)


def test_its_new_mail_is_always_pushed_and_nobody_elses(hub, pushes, monkeypatch):
    _used("phone@claude-ai")  # once, and never from a chat
    with as_("phone@claude-ai"):
        _send("trader/pc")
    assert pushes == []
    with as_("trader@pc"):
        _send(HUB)
        _send(HUB)
    assert pushes == [f"New mail for {HUB}"], "one in ten minutes"
    monkeypatch.setattr(settings, "kb_mail_push_hours", 0)
    with as_("trader@pc"):
        _send(HUB, urgent=True)
    assert len(pushes) == 1, "0 hours switches every push off"


def test_a_chat_uses_it_like_any_other_mailbox(hub, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_over_mcp", True)
    _used("phone@claude-ai", "trader@pc", "acme@server")
    with scope.use_principal(scope.OWNER_SIGNED_IN), mail_takeover.acting_as(HUB):
        assert _listed() == {"trader/pc", "acme/server"}
        msg = _send("acme/server")
    assert msg.from_address == HUB and msg.over_app, "marked as written in a chat"
