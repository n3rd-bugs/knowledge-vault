"""Session mail, the rules (kbcore.mail, owner decision 2026-12-18).

Who may write to whom, what a message proves, and that none is lost, repeated, edited or
indexed. The HTTP surface and the script are in test_session_mail_client.py, the owner's
pool page in test_web_mail.py.
"""

from __future__ import annotations

import threading

import pytest

from kbcore import (
    enrolment,
    mail,
    mail_identity,
    mail_pools,
    principals,
    project_tokens,
    scope,
    search,
)
from kbcore.config import settings
from kbcore.db import connect
from kbcore.errors import InvalidOperation, NotFound
from kbcore.ingest import ingest


def _token(name: str, *projects: str, rw: bool = True, role: str = "contributor") -> str:
    _pid, secret = principals.create_principal(name, kind="token", role=role)
    for p in projects:
        principals.grant(name, p, rw=rw)
    return secret


def as_(name: str):
    return scope.use_principal(principals.resolve_name(name))


_n = iter(range(10**6))


def _send(to, subject="Hello", body="text", **kw):
    msg, again = mail.send(to, subject, body, kw.pop("client_id", f"test-id-{next(_n):06d}"), **kw)
    assert not again
    return msg


@pytest.fixture()
def trader(kb):
    ingest("trader", "note", "seed", "seed body")
    ingest("acme", "note", "seed", "another seed body")
    _token("trader@pc", "trader")
    _token("trader@server", "trader")
    _token("acme@server", "acme")


# ---------------------------------------------------------------- the normal path


def test_a_message_reaches_the_other_machine_and_the_sender_sees_it_read_and_done(trader):
    with as_("trader@server"):
        msg = _send("trader/pc", "Relay ready", "Please verify.")
        assert (msg.from_address, msg.to_address, msg.seq) == ("trader/server", "trader/pc", 1)
    with as_("trader@pc"):
        me, msgs = mail.inbox()
        assert (str(me), [m.body for m in msgs]) == ("trader/pc", ["Please verify."])
        assert mail.mark([msg.id]) == [msg.id]
        assert mail.inbox(only_unread=True)[1] == [], "shown once, so not new any more"
        assert [m.id for m in mail.inbox()[1]] == [msg.id], "but open until it is done"
        mail.mark([msg.id], done=True)
        assert mail.inbox()[1] == []
    with as_("trader@server"):
        (seen,) = mail.sent()
        assert seen.read_at and seen.done_at and seen.read_at <= seen.done_at


def test_reading_does_not_mark_so_a_lost_reply_shows_the_message_again(trader):
    with as_("trader@server"):
        msg = _send("trader/pc")
    with as_("trader@pc"):
        for _ in range(3):  # the answer never arrived: the session never confirmed
            assert [m.id for m in mail.inbox(only_unread=True)[1]] == [msg.id]


def test_marking_keeps_the_first_time(trader):
    with as_("trader@server"):
        msg = _send("trader/pc")
    with as_("trader@pc"):
        mail.mark([msg.id], done=True)
        first = mail.get(msg.id)
        mail.mark([msg.id], done=True)
        assert mail.get(msg.id) == first


def test_a_reply_goes_back_without_naming_the_receiver(trader):
    with as_("trader@server"):
        question = _send("trader/pc", "Q", "Ready?")
    with as_("trader@pc"):
        answer = _send(None, "Re", "Yes.", reply_to=question.id)
        assert (answer.to_address, answer.reply_to) == ("trader/server", question.id)
    with as_("acme@server"), pytest.raises(NotFound):
        _send(None, "Re", "Hm.", reply_to=question.id)


def test_a_session_that_only_ever_sent_can_be_answered(trader):
    with as_("trader@server"):
        question = _send("trader/pc", label="orchestrator")
    with as_("trader@pc"):
        assert _send(None, reply_to=question.id).to_address == "trader/server/orchestrator"


def test_labels_separate_sessions_of_one_machine(trader):
    with as_("trader@server"):
        mail.inbox(label="orchestrator")  # this session has used its mailbox once
        mail.inbox(label="review")
    with as_("trader@pc"):
        msg = _send("trader/server/orchestrator", label="pc")
        assert msg.from_address == "trader/pc/pc"
        with pytest.raises(NotFound):
            _send("trader/server/orchestrater")  # a typo is an error, not a lost message
    with as_("trader@server"):
        assert [m.id for m in mail.inbox(label="orchestrator")[1]] == [msg.id]
        assert mail.inbox(label="review")[1] == [] and mail.inbox()[1] == []


# ---------------------------------------------------------------- who may talk


def test_other_projects_need_a_common_pool_and_pools_do_not_chain(trader):
    ingest("sungrow", "note", "seed", "a third seed body")
    _token("sungrow@server", "sungrow")
    with as_("trader@pc"), pytest.raises(NotFound) as refused:
        _send("acme/server")
    with as_("trader@pc"), pytest.raises(NotFound) as missing:
        _send("no-such-project/server")
    assert str(refused.value).replace("acme", "X") == str(missing.value).replace(
        "no-such-project", "X"
    ), "a project outside the pool must look exactly like one that does not exist"

    one, two = mail_pools.create_pool("one"), mail_pools.create_pool("two")
    mail_pools.add_project(one, "trader")
    mail_pools.add_project(one, "acme")
    mail_pools.add_project(two, "acme")
    mail_pools.add_project(two, "sungrow")
    with as_("trader@pc"):
        _send("acme/server")
        with pytest.raises(NotFound):
            _send("sungrow/server")
        assert "sungrow/server" not in {p.address for p in mail_identity.peers()[1]}
    with as_("acme@server"):
        assert len(mail.inbox()[1]) == 1
        _send("sungrow/server")

    mail_pools.remove_project(one, "trader")
    with as_("trader@pc"), pytest.raises(NotFound):
        _send("acme/server")


def test_nobody_but_the_receiver_can_read_or_mark_and_outsiders_see_nothing(trader):
    _token("trader@laptop", "trader")
    with as_("trader@server"):
        msg = _send("trader/pc")
    for outsider in ("trader@laptop", "acme@server"):
        with as_(outsider):
            assert mail.inbox()[1] == []
            assert mail.mark([msg.id], done=True) == []
            with pytest.raises(NotFound):
                mail.get(msg.id)
    with as_("trader@server"):
        assert mail.get(msg.id).body == "text", "the sender may read its own copy"
        assert mail.mark([msg.id], done=True) == [], "but cannot mark it done for the receiver"


def test_the_master_token_cannot_use_mail(trader):
    for use in (lambda: _send("trader/pc", project="trader"), lambda: mail.inbox("trader")):
        with pytest.raises(InvalidOperation, match="master token"):
            use()


@pytest.mark.parametrize(
    ("name", "kw", "why"),
    [
        ("trader@viewer", {"rw": False}, "not writable"),  # may read the project, not write it
        ("trader@reader", {"role": "reader"}, "not available"),  # its role has no saving
        ("ann", {}, "own KB token"),  # a person's token proves no machine
        ("trader2@pc", {}, "own KB token"),  # another project's token with a grant on this one
    ],
)
def test_a_token_that_may_not_use_mail_is_refused_and_has_no_mailbox(trader, name, kw, why):
    """The names are well-formed on purpose: it must be the RIGHT that is missing."""
    _token(name, "trader", **kw)
    with as_(name):
        for use in (lambda: _send("trader/pc", project="trader"), lambda: mail.inbox("trader")):
            with pytest.raises(InvalidOperation, match=why):
                use()
    with as_("trader@pc"):
        with pytest.raises(NotFound):
            _send(f"trader/{name.rpartition('@')[2]}" if name != "trader2@pc" else "trader2/pc")
        assert {p.address for p in mail_identity.peers()[1]} == {"trader/server"}


def test_a_web_login_cannot_use_mail_even_with_write_access(trader):
    principals.create_principal(
        "trader@web", kind="google", email="ann@example.com", role="contributor"
    )
    principals.grant("trader@web", "trader", rw=True)
    with as_("trader@web"), pytest.raises(InvalidOperation, match="web logins"):
        mail.inbox("trader")


def test_an_expired_token_has_no_mailbox(trader):
    with connect() as conn, conn.transaction():
        conn.execute(
            "UPDATE principals SET expires_at = now() - interval '1 second' WHERE name = %s",
            ("trader@pc",),
        )
    with as_("trader@server"):
        with pytest.raises(NotFound):
            _send("trader/pc")
        assert mail_identity.peers()[1] == []


def test_a_project_token_cannot_make_itself_another_sender(trader):
    """The name proves the machine, so nobody but the owner may hand out another name."""
    with as_("trader@server"):
        for machine in ("pc", "owner", "somewhere-new"):
            with pytest.raises(InvalidOperation):
                project_tokens.issue("trader", machine=machine)
        # The detour: a code redeems to a token without a machine in its name, and that
        # one could issue any name.
        with pytest.raises(InvalidOperation, match="only the KB owner"):
            enrolment.create_code(project="trader")
        renewed = project_tokens.issue("trader", machine="server")  # its own is fine
    assert renewed.replaced and principals.resolve_token(renewed.token).name == "trader@server"
    _token("alice", "trader")
    with as_("alice"):
        with pytest.raises(InvalidOperation, match="only the KB owner"):
            project_tokens.issue("trader", machine="pc")  # would lock the real pc out
        project_tokens.issue("trader", machine="alice-box")
    # A PERSON whose name has an "@" in it is no machine, and may still set up a new one.
    principals.create_principal(
        "bob@example.com", kind="google", email="bob@example.com", role="contributor"
    )
    principals.grant("bob@example.com", "trader", rw=True)
    with as_("bob@example.com"):
        project_tokens.issue("trader", machine="bob-box")
        with pytest.raises(InvalidOperation, match="only the KB owner"):
            project_tokens.issue("trader", machine="pc")
    with pytest.raises(InvalidOperation, match="owner"):
        project_tokens.issue("trader", machine="Owner")  # not even by the owner's mistake


def test_a_project_name_that_is_no_address_is_refused_before_it_can_block_a_mailbox(trader):
    pool = mail_pools.create_pool("odd")
    mail_pools.add_project(pool, "trader")
    for odd in ("My Project", "_x", "trader/pc", "p" * 64):
        with connect() as conn, conn.transaction():
            conn.execute("INSERT INTO projects (name) VALUES (%s)", (odd,))
        mail_pools.add_project(pool, odd)
        _token(f"{odd}@box", odd)
        with as_(f"{odd}@box"), pytest.raises(InvalidOperation, match="in an address is"):
            _send("trader/pc", project=odd)
    with as_("trader@pc"):
        assert mail.inbox()[1] == []
        assert {p.address for p in mail_identity.peers()[1]} == {"trader/server"}


def test_only_mail_of_the_callers_own_machine_is_mentioned(trader):
    _token("trader@pc2", "trader")
    with as_("trader@pc"):
        mail.inbox(label="main")
    with as_("trader@server"):
        _send("trader/pc/main", urgent=True)
        _send("trader/pc")
        _send("trader/pc2")  # its name only begins like this machine's
    with as_("trader@pc"):
        assert mail.unread_elsewhere() == [("trader/pc/main", 1, True)]
        assert mail.unread_elsewhere(label="main") == [("trader/pc", 1, False)]
    with as_("trader@server"):
        assert mail.unread_elsewhere() == []


def test_the_sender_is_the_token_not_what_the_caller_says(trader):
    with as_("trader@pc"):
        with pytest.raises(InvalidOperation):
            _send("acme/server", project="acme")  # not this token's project
        msg = _send("trader/server", label="server")
        for label in ("owner", "OWNER"):
            with pytest.raises(InvalidOperation):
                _send("trader/server", label=label)
    sender = mail_identity.parse_address(msg.from_address)
    assert (sender.verified, sender.label) == ("trader/pc", "server")


def test_a_machine_whose_token_was_revoked_has_no_mailbox(trader):
    with as_("trader@pc"):
        mail.inbox()
    principals.revoke("trader@pc")
    with as_("trader@server"):
        with pytest.raises(NotFound):
            _send("trader/pc")
        assert mail_identity.peers()[1] == []


def test_pools_are_owner_only(trader):
    pool = mail_pools.create_pool("p")
    with as_("trader@pc"):
        for call in (
            mail_pools.list_pools,
            mail_identity.overview,
            lambda: mail_pools.create_pool("x"),
            lambda: mail_pools.delete_pool(pool),
            lambda: mail_pools.add_project(pool, "trader"),
            lambda: mail_pools.remove_project(pool, "trader"),
        ):
            with pytest.raises(InvalidOperation):
                call()
    assert [p.name for p in mail_pools.list_pools()] == ["p"]


# ---------------------------------------------------------------- nothing lost or repeated


def test_the_same_message_id_is_stored_once(trader):
    with as_("trader@server"):
        ident = "20261218T072609Z-trader/pc-0a1b2c3d"  # the trading sessions' own format
        first, _ = mail.send("trader/pc", "S", "body", ident)
        again, already = mail.send("trader/pc", "S", "body", ident)
        assert already and again == first
        with pytest.raises(InvalidOperation, match="different message"):
            mail.send("trader/pc", "S", "another body", ident)
        with pytest.raises(InvalidOperation, match="different message"):
            mail.send("trader/pc", "S", "body", ident, urgent=True)  # must not stay ordinary
    with as_("trader@pc"):
        assert len(mail.inbox()[1]) == 1


def test_a_repeat_is_answered_even_when_the_hour_is_used_up(trader, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 1)
    with as_("trader@server"):
        mail.send("trader/pc", "S", "body", "retry-me-1")
        assert mail.send("trader/pc", "S", "body", "retry-me-1")[1] is True


def test_each_receiver_gets_gap_free_numbers_under_concurrent_senders(trader):
    errors = []

    def burst(name: str) -> None:
        try:
            with as_(name):
                for _ in range(6):
                    _send("trader/pc/x", label="")
        except Exception as e:  # surfaced below; a thread must not die silently
            errors.append(e)

    _token("trader@laptop", "trader")
    with as_("trader@pc"):
        mail.inbox(label="x")
    threads = [
        threading.Thread(target=burst, args=(n,)) for n in ("trader@server", "trader@laptop")
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    with as_("trader@pc"):
        msgs = mail.inbox(label="x")[1]
    assert [m.seq for m in msgs] == list(range(1, 13)), "1..n, in order, without a gap"
    assert [m.id for m in msgs] == sorted(m.id for m in msgs)


# ---------------------------------------------------------------- limits and contents


def test_limits_are_per_address_and_urgent_mail_is_counted_apart(trader, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 2)
    monkeypatch.setattr(settings, "kb_mail_urgent_hourly_limit", 1)
    with as_("trader@server"):
        _send("trader/pc", label="a")
        _send("trader/pc", label="a")
        with pytest.raises(mail.MailLimit, match="not sent"):
            _send("trader/pc", label="a")
        _send("trader/pc", label="b")  # another session's allowance is its own
        _send("trader/pc", label="a", urgent=True)  # ordinary mail cannot block a notice
        with pytest.raises(mail.MailLimit):
            _send("trader/pc", label="a", urgent=True)
        me, ordinary, urgent, _now = mail.usage(label="a")
        assert (str(me), ordinary, urgent) == ("trader/server/a", 2, 1)


def test_changing_labels_does_not_get_round_the_limit_for_ever(trader, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 1)
    with as_("trader@server"):
        for n in range(mail.TOKEN_LIMIT_FACTOR):
            _send("trader/pc", label=f"l{n}")
        with pytest.raises(mail.MailLimit, match="all sessions on trader/server together"):
            _send("trader/pc", label="one-more")


def test_the_hour_ends(trader, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 1)
    with as_("trader@server"):
        _send("trader/pc")
        with pytest.raises(mail.MailLimit):
            _send("trader/pc")
        with connect() as conn, conn.transaction():
            conn.execute("UPDATE mail_messages SET created_at = now() - interval '61 minutes'")
        _send("trader/pc")
        assert mail.usage()[1] == 1


def test_a_limit_of_zero_switches_sending_off_including_urgent_mail(trader, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 0)
    with as_("trader@server"):
        for urgent in (False, True):
            with pytest.raises(mail.MailLimit, match="switched off"):
                _send("trader/pc", urgent=urgent)


@pytest.mark.parametrize(
    ("subject", "body", "where"),
    [
        ("ok", "text\nprivate password=hunter42", "body line 2"),
        ("private password=hunter42", "ok", "subject line 1"),
        ("ok", "text\npassword:\n  hunter42", "body line 3"),
    ],
)
def test_a_mail_refusal_names_the_field_and_line_only(subject, body, where):
    with pytest.raises(InvalidOperation) as err:
        mail.check_text(subject, body)
    assert where in str(err.value) and "credential" in str(err.value)
    assert "hunter42" not in str(err.value) and "private" not in str(err.value)


def test_a_message_with_a_credential_is_refused_and_never_echoed(trader):
    secret = "ghp_" + "0" * 36
    with as_("trader@server"):
        for subject, body in (("ok", f"use {secret} please"), (f"key {secret}", "ok")):
            with pytest.raises(InvalidOperation) as e:
                _send("trader/pc", subject, body)
            assert secret not in str(e.value)
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM mail_messages").fetchone() == (0,)


def test_the_body_is_kept_byte_for_byte_and_signatures_and_hashes_pass(trader):
    body = (
        "Id: 1\r\nFrom: trader/pc  \n\ttab, émoji 🚦, trailing space \n"
        f"MANIFEST.sha256 = {'3f9c' * 16}\n"
        "-----BEGIN SSH SIGNATURE-----\n"
        "U1NIU0lHAAAAAQAAADMAAAALc3NoLWVkMjU1MTkAAAAgq0Vn3y0fWcJ1XKpU0ZsW7m\n"
        "-----END SSH SIGNATURE-----\n\n"
    )
    with as_("trader@server"):
        msg = _send("trader/pc", "signed", body)
    with as_("trader@pc"):
        assert mail.get(msg.id).body == body


@pytest.mark.parametrize(
    ("subject", "body"),
    [("", "x"), ("  ", "x"), ("s" * 201, "x"), ("s", ""), ("s", " \n"), ("s", "x" * 16385)],
)
def test_empty_and_oversized_messages_are_refused(trader, subject, body):
    with as_("trader@server"), pytest.raises(InvalidOperation):
        _send("trader/pc", subject, body)


@pytest.mark.parametrize("to", ["trader", "trader/", "/pc", "a/b/c/d", "trader/p c", "trader/../x"])
def test_a_malformed_address_is_refused(trader, to):
    with as_("trader@server"), pytest.raises(InvalidOperation, match="an address is"):
        _send(to)


def test_mail_is_not_knowledge(trader):
    with connect() as conn:
        before = [
            conn.execute(f"SELECT count(*) FROM {t}").fetchone()  # noqa: S608 — constants
            for t in ("items", "sources", "chunks", "ingest_queue", "review_queue")
        ]
    with as_("trader@server"):
        _send("trader/pc", "zebrafish", "the zebrafish quartz handover is at noon")
    with connect() as conn:
        after = [
            conn.execute(f"SELECT count(*) FROM {t}").fetchone()  # noqa: S608 — constants
            for t in ("items", "sources", "chunks", "ingest_queue", "review_queue")
        ]
    assert before == after
    assert all("zebrafish" not in h.snippet for h in search.search("zebrafish quartz handover"))


# ---------------------------------------------------------------- presence


def test_a_waiting_session_is_shown_as_waiting_until_it_stops_checking(trader):
    with as_("trader@pc"):
        mail.inbox(hold_seconds=900)
    with as_("trader@server"):
        (peer,) = mail_identity.peers()[1]
        assert (peer.address, peer.listening, peer.hold_seconds) == ("trader/pc", True, 900)
    with connect() as conn, conn.transaction():
        conn.execute("UPDATE mail_boxes SET listening_until = now() - interval '1 second'")
    with as_("trader@server"):
        assert mail_identity.peers()[1][0].listening is False, "it stopped checking"
    with as_("trader@pc"):
        mail.inbox(hold_seconds=0)
        mail.inbox(hold_seconds=-1)
    with as_("trader@server"):
        assert mail_identity.peers()[1][0].listening is False, "it said that it stopped"


def test_the_list_of_peers_begins_with_the_one_seen_last(trader):
    """So that a list that is too long to show loses its oldest end."""
    with connect() as conn, conn.transaction():
        conn.execute(
            "INSERT INTO mail_boxes (address, project, machine, label, last_seen_at) "
            "SELECT 'trader/pc/' || l, 'trader', 'pc', l, now() - d * interval '1 day' "
            "FROM (VALUES ('a', 40), ('b', 1), ('c', 3), ('d', 1)) v(l, d)"
        )
    with as_("trader@server"):
        order = [p.address for p in mail_identity.peers()[1]]
    assert order == ["trader/pc/b", "trader/pc/d", "trader/pc/c", "trader/pc/a", "trader/pc"]


def test_the_owner_sees_mail_that_waits_for_a_machine_that_never_looked(trader):
    with as_("trader@server"):
        _send("trader/pc", urgent=True)
    boxes = {b.address: b for b in mail_identity.overview()}
    assert boxes["trader/pc"].waiting == 1 and boxes["trader/pc"].last_seen_at is None


def test_a_machine_that_never_looked_is_still_a_peer_and_looking_once_is_not_waiting(trader):
    with as_("trader@server"):
        (peer,) = mail_identity.peers()[1]
        assert (peer.address, peer.last_seen_at, peer.listening) == ("trader/pc", None, False)
    with as_("trader@pc"):
        mail.inbox()
    with as_("trader@server"):
        (peer,) = mail_identity.peers()[1]
        assert peer.last_seen_at is not None and peer.listening is False
