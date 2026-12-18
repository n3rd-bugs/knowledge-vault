"""Channels of session mail (kbcore.mail_channels, kbcore.mail_posts; owner decision 2026-12-18).

Every channel is visible to every session, only the owner lets a session in, and what is said
in a channel reaches everyone in it. The script's side is in test_mail_channels_client.py, the
owner's page in test_web_mail.py.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest

from kbcore import (
    mail,
    mail_board,
    mail_channel_admin,
    mail_channels,
    mail_identity,
    mail_notice,
    mail_posts,
    principals,
    scope,
    search,
)
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound
from kbcore.ingest import ingest


def _token(name: str) -> None:
    project = name.split("@")[0]
    principals.create_principal(name, kind="token", role="contributor")
    principals.grant(name, project, rw=True)


def as_(name: str):
    return scope.use_principal(principals.resolve_name(name))


_n = iter(range(10**6))


def _post(channel="cpu", subject="I build", body="text", **kw):
    """``(post, receivers, earlier)`` of a post that must be new."""
    post, again, receivers, earlier = mail_posts.post(
        channel, subject, body, kw.pop("client_id", f"test-id-{next(_n):06d}"), **kw
    )
    assert not again
    return post, receivers, earlier


def _ask(reason: str = "to build", label: str = ""):
    """As the session itself: say what it is there for, then ask to join."""
    mail_channels.register(f"Works on {label or 'the project'}", label=label)
    return mail_channels.ask("cpu", reason, label=label)


def _join(name: str, channel: int, label: str = "") -> str:
    with as_(name):
        me, found = _ask(label=label)
        assert found.state(str(me)) == "asked"
    mail_channel_admin.decide(channel, str(me), admit=True)
    return str(me)


@pytest.fixture()
def cpu(kb) -> int:
    """One channel, and three machines of three projects that could join it."""
    for name in ("trader@pc", "acme@server", "ax3@server"):
        ingest(name.split("@")[0], "note", "seed", f"seed body for {name}")
        _token(name)
    return mail_channel_admin.create_channel("cpu", "Who uses the CPU of the server, and when")


# ---------------------------------------------------------------- visible to all, joined by leave


def test_every_session_sees_every_channel_and_what_it_is_for(cpu):
    mail_channel_admin.create_channel("data-sets", "Which data is ready")
    for name in ("trader@pc", "ax3@server"):
        with as_(name):
            me, found = mail_channels.channels()
        assert [(c.name, c.purpose, c.state(str(me))) for c in found] == [
            ("cpu", "Who uses the CPU of the server, and when", ""),
            ("data-sets", "Which data is ready", ""),
        ]


def test_only_the_owner_lets_a_session_in(cpu):
    with as_("trader@pc"):
        with pytest.raises(InvalidOperation, match="what this session is there for"):
            mail_channels.ask("cpu", "the release gate needs a quiet server")
        me, found = _ask("the release gate needs a quiet server")
        assert found.state(str(me)) == "asked"
        for call in (
            lambda: mail_channel_admin.decide(cpu, "trader/pc", admit=True),
            lambda: mail_channel_admin.create_channel("mine", "x"),
            lambda: mail_channel_admin.set_purpose(cpu, "x"),
            lambda: mail_channel_admin.close_channel(cpu),
            lambda: mail_channel_admin.overview(),
            lambda: mail_channel_admin.get_channel(cpu),
            lambda: mail_posts.posts_for_owner(cpu),
            lambda: mail_posts.take_down_for_owner(cpu, 1),
        ):
            with pytest.raises(Exception, match="owner"):
                call()
        with pytest.raises(InvalidOperation, match="not in the channel"):
            _post()
    (asking,) = mail_channel_admin.get_channel(cpu).asking
    assert (asking.address, asking.reason) == ("trader/pc", "the release gate needs a quiet server")
    mail_channel_admin.decide(cpu, "trader/pc", admit=True)
    assert [m.address for m in mail_channel_admin.get_channel(cpu).members] == ["trader/pc"]
    with as_("trader@pc"):
        (notice,) = mail.inbox(only_unread=True)[1]
        assert (notice.from_address, notice.subject) == ("kb", "You are now in the channel cpu")
        assert "Who uses the CPU" in notice.body
        _post()


@pytest.mark.parametrize("member", [False, True], ids=["refused", "removed"])
def test_a_session_that_was_refused_or_removed_is_told_and_may_ask_again(cpu, member):
    with as_("trader@pc"):
        _ask("first")
    if member:
        mail_channel_admin.decide(cpu, "trader/pc", admit=True)
    mail_channel_admin.decide(cpu, "trader/pc", admit=False)
    with as_("trader@pc"):
        assert ("removed you" if member else "did not let you") in mail.inbox()[1][-1].subject
        with pytest.raises(InvalidOperation, match="not in the channel"):
            _post()
        me, found = mail_channels.ask("cpu", "second")
        assert found.state(str(me)) == "asked", "the old approval does not come back"
    assert mail_channel_admin.get_channel(cpu).asking[0].reason == "second"


def test_asking_twice_neither_joins_nor_loses_a_place(cpu):
    _join("trader@pc", cpu)
    with as_("trader@pc"):
        me, found = mail_channels.ask("cpu", "something else")
        assert found.state(str(me)) == "member"
    (member,) = mail_channel_admin.get_channel(cpu).members
    assert member.reason == "to build", "what the owner approved stays on the page"
    with as_("trader@pc"):
        _post(until="1h")
        assert mail_channels.leave("cpu") == (me, [1])
        with pytest.raises(NotFound):
            mail_channels.leave("cpu")
        assert mail_posts.take_down("cpu", 1).taken_down_at, "its own post, after it has left"
    with pytest.raises(NotFound):
        mail_channel_admin.decide(cpu, "trader/pc", admit=True)


def test_the_owner_lets_in_what_the_page_showed_and_nothing_else(cpu):
    with as_("trader@pc"):
        _ask("only to read along")
    shown = mail_channel_admin.get_channel(cpu).asking[0].said
    with as_("trader@pc"):
        mail_channels.register("Deletes old data sets")
    with pytest.raises(InvalidOperation, match="has changed what it says"):
        mail_channel_admin.decide(cpu, "trader/pc", admit=True, shown=shown)
    with as_("trader@pc"):
        mail_channels.register("Works on the project")
        mail_channels.ask("cpu", "to give orders")
    with pytest.raises(InvalidOperation, match="has changed what it says"):
        mail_channel_admin.decide(cpu, "trader/pc", admit=True, shown=shown)
    assert mail_channel_admin.get_channel(cpu).members == ()
    with as_("trader@pc"):
        mail_channels.ask("cpu", "only to read along")
    browser = shown.replace("\n", "\r\n")  # a form sends line ends like this
    mail_channel_admin.decide(cpu, "trader/pc", admit=True, shown=browser)
    assert [m.address for m in mail_channel_admin.get_channel(cpu).members] == ["trader/pc"]


def test_a_session_cannot_leave_or_change_its_request_in_the_middle_of_a_decision(cpu):
    """It would be told that it is in the channel after it had taken its request back."""
    with as_("trader@pc"):
        _ask()

    def run(call, *args) -> None:
        with as_("trader@pc"):
            call(*args)

    for call, args in ((mail_channels.ask, ("cpu", "x")), (mail_channels.leave, ("cpu",))):
        thread = threading.Thread(target=run, args=(call, *args))
        with transaction() as conn:
            mail_notice.lock_sending(conn)  # as the decision does
            thread.start()
            thread.join(0.5)
            assert thread.is_alive(), f"{call.__name__} did not wait"
        thread.join(10)
        assert not thread.is_alive()
    with pytest.raises(NotFound):
        mail_channel_admin.decide(cpu, "trader/pc", admit=True)


def test_one_machine_cannot_fill_the_owners_page_with_requests(cpu):
    other = mail_channel_admin.create_channel("data-sets", "Which data is ready")
    with as_("trader@pc"):
        for n in range(mail_channels.MAX_OPEN_REQUESTS):
            _ask(label=f"s{n}")
        _ask("asked again", label="s0")
        for label in ("", "one-more"):
            with pytest.raises(InvalidOperation, match="already have 10 requests open"):
                _ask(label=label)
        mail_channels.leave("cpu", label="s0")
        _ask(label="one-more")
        with pytest.raises(InvalidOperation, match="requests open"):
            mail_channels.ask("data-sets", "x", label="s1")
    with as_("ax3@server"):
        _ask()
    mail_channel_admin.close_channel(cpu)  # its requests are over
    with as_("trader@pc"):
        mail_channels.ask("data-sets", "x", label="s1")
    assert len(mail_channel_admin.get_channel(other).asking) == 1


def test_a_closed_channel_takes_no_posts_and_its_members_are_told(cpu):
    for name in ("trader@pc", "ax3@server"):
        _join(name, cpu)
    with as_("acme@server"):
        _ask()
    with as_("ax3@server"):
        _post(until="1h", client_id="the-same-id")
    with pytest.raises(InvalidOperation, match="already a channel"):
        mail_channel_admin.create_channel("cpu", "another purpose")
    mail_channel_admin.close_channel(cpu)
    with as_("acme@server"):
        (told,) = mail.inbox()[1]
        assert "was closed" in told.subject, "it was promised an answer"
    with as_("trader@pc"):
        assert mail_channels.channels()[1] == []
        old, closed = mail.inbox()[1][-2:]
        assert "was closed" in closed.subject and old.channel == "cpu"
        with pytest.raises(NotFound):
            _post()
    for call in (mail_channel_admin.get_channel, lambda n: mail_posts.take_down_for_owner(n, 1)):
        with pytest.raises(NotFound):
            call(cpu)
    # The name is free again, but for a new channel that nobody is in.
    new = mail_channel_admin.create_channel("cpu", "another purpose")
    assert new != cpu and mail_channel_admin.get_channel(new).members == ()
    _join("trader@pc", new)
    with as_("trader@pc"):
        assert mail_posts.board("cpu")[1] == []
        with pytest.raises(InvalidOperation, match="is closed"):
            _post(reply_to=mail_posts.post_behind(old.id).id)
    # A retry after all this must not say that the post is on the new board.
    _join("ax3@server", new)
    with as_("ax3@server"), pytest.raises(InvalidOperation, match="closed since"):
        _post(until="1h", client_id="the-same-id")


@pytest.mark.parametrize("name", ["", "x", "CPU load", "-cpu", "a/b", "c" * 42, "cpu\n"])
def test_a_channel_name_is_simple(kb, name):
    if name == "cpu\n":  # surrounding space is trimmed, not refused
        assert mail_channel_admin.create_channel(name, "x") > 0
        return
    with pytest.raises(InvalidOperation):
        mail_channel_admin.create_channel(name, "x")


def test_purposes_and_reasons_hold_no_credential(cpu):
    secret = "ghp_" + "0" * 36
    with pytest.raises(InvalidOperation, match="must not be stored"):
        mail_channel_admin.set_purpose(cpu, f"key {secret}")
    with as_("trader@pc"):
        for call in (
            lambda: mail_channels.ask("cpu", f"key {secret}"),
            lambda: mail_channels.register(f"key {secret}"),
        ):
            with pytest.raises(InvalidOperation) as e:
                call()
            assert secret not in str(e.value)


def test_a_session_says_what_it_is_there_for(cpu):
    _token("trader@server")
    with as_("trader@server"):
        mail_channels.register("Runs the live trader")
        mail_channels.register("Runs the live trader and the release gate", label="main")
    with as_("trader@pc"):
        found = {p.address: p.purpose for p in mail_identity.peers()[1]}
    assert found == {
        "trader/server": "Runs the live trader",
        "trader/server/main": "Runs the live trader and the release gate",
    }


# ---------------------------------------------------------------- everyone in it is told


def test_a_post_reaches_every_member_and_each_handles_its_own_copy(cpu):
    for name in ("trader@pc", "acme@server"):
        _join(name, cpu)
    main = _join("ax3@server", cpu, label="main")
    with as_("trader@pc"):
        post, receivers, _ = _post(subject="Gate starts", body="Please no builds.\n")
        assert (post.no, receivers) == (1, 2)
        assert all(m.channel is None for m in mail.inbox()[1]), "no copy for the sender"
    with as_("acme@server"):
        copy = mail.inbox()[1][-1]
        assert (copy.channel, copy.post_no, copy.from_address) == ("cpu", 1, "trader/pc")
        assert copy.body == "Please no builds.\n"
        mail.mark([copy.id], done=True)
        assert mail_posts.post_behind(copy.id).id == post.id
    with as_("ax3@server"):
        assert mail.inbox()[1] == [], "another session of the same machine did not join"
        (theirs,) = [m for m in mail.inbox(label="main")[1] if m.channel]
        assert theirs.read_at is None and main == "ax3/server/main"
        assert mail_posts.post_behind(copy.id) is None, "not this mailbox's copy"


def test_a_session_outside_sees_nothing_of_what_is_said(cpu):
    _join("trader@pc", cpu)
    with as_("trader@pc"):
        _post(until="2h")
    with as_("ax3@server"):
        for call in (lambda: mail_posts.board("cpu"), lambda: mail_posts.read_post("cpu", 1)):
            with pytest.raises(InvalidOperation, match="not in the channel"):
                call()
        for no in (1, 2):  # one that exists and one that does not: the same answer
            with pytest.raises(NotFound, match=f"has no post {no} in cpu"):
                mail_posts.take_down("cpu", no)
        with pytest.raises(NotFound):
            mail_posts.board("no-such-channel")


def test_a_member_whose_token_is_not_valid_now_reads_the_post_later(cpu):
    for name in ("trader@pc", "ax3@server"):
        _join(name, cpu)
    _expire("ax3@server", "now() - interval '1 minute'")
    with as_("trader@pc"):
        assert _post(until="1h")[1] == 1
        mail_posts.take_down("cpu", 1)
    _expire("ax3@server", "NULL")
    with as_("ax3@server"):
        subjects = [m.subject for m in mail.inbox()[1]]
    assert subjects[1:] == ["I build", "Off the board of cpu: post 1 from trader/pc"]


def _expire(name: str, when: str) -> None:
    with connect() as conn, conn.transaction():
        conn.execute(f"UPDATE principals SET expires_at = {when} WHERE name = %s", (name,))  # noqa: S608


def test_posting_the_same_id_twice_posts_once_and_says_again_who_was_first(cpu):
    for name in ("trader@pc", "ax3@server"):
        _join(name, cpu)
    with as_("ax3@server"):
        _post(subject="Firmware build", until="1h")
    with as_("trader@pc"):
        post, receivers, earlier = _post(client_id="same-id-1", until="2h")
        assert (receivers, [p.no for p in earlier]) == (1, [1])
        _post(subject="one more", until="1h")  # later than the first attempt: not "before"
        # The answer to the first attempt was lost. Without the list, the sender would think
        # that nobody was there before.
        again = mail_posts.post("cpu", "I build", "text", "same-id-1", until="2h")
        assert (again[0].id, again[1], [p.no for p in again[3]]) == (post.id, True, [1])
        with pytest.raises(InvalidOperation, match="already used"):
            mail_posts.post("cpu", "I build", "something else", "same-id-1")
    with as_("ax3@server"):
        assert [m.post_no for m in mail.inbox()[1] if m.channel] == [2, 3]
    # The session was removed before it could try again: the post is there all the same, but what
    # is on the board is for members.
    mail_channel_admin.decide(cpu, "trader/pc", admit=False)
    with as_("trader@pc"):
        again = mail_posts.post("cpu", "I build", "text", "same-id-1", until="2h")
        assert (again[0].id, again[1], again[3]) == (post.id, True, [])


def test_everyone_in_the_channel_can_see_who_has_read_a_post(cpu):
    for name in ("trader@pc", "ax3@server", "acme@server"):
        _join(name, cpu)
    with as_("trader@pc"):
        _post()
    with as_("ax3@server"):
        mail.mark([m.id for m in mail.inbox()[1] if m.channel])
    with as_("trader@pc"):
        readers = dict(mail_posts.read_post("cpu", 1)[1])
    assert set(readers) == {"acme/server", "ax3/server"}, "everyone but the sender"
    assert readers["ax3/server"] and readers["acme/server"] is None


def test_posts_and_direct_messages_have_separate_limits(cpu, monkeypatch):
    monkeypatch.setattr(settings, "kb_mail_hourly_limit", 2)
    monkeypatch.setattr(settings, "kb_mail_channel_hourly_limit", 2)
    _token("trader@server")
    for name in ("trader@pc", "ax3@server"):
        _join(name, cpu)
    with as_("trader@pc"):
        for _ in range(2):
            _post()
        with pytest.raises(mail.MailLimit, match="2 posts"):
            _post()
        _post(urgent=True)
        for n in range(2):  # the copies of the posts do not count here
            mail.send("trader/server", "S", "x", f"direct-{n:04d}")
        assert mail.usage()[1:3] == (2, 0)
        with pytest.raises(mail.MailLimit):
            mail.send("trader/server", "S", "x", "direct-9999")
        monkeypatch.setattr(settings, "kb_mail_hourly_limit", 0)
        with pytest.raises(mail.MailLimit, match="switched off"):
            _post(urgent=True)


def test_a_notice_from_the_kb_cannot_be_answered_or_imitated(cpu):
    _join("trader@pc", cpu)
    with as_("trader@pc"):
        (notice,) = mail.inbox()[1]
        with pytest.raises(InvalidOperation, match="cannot be answered"):
            mail.send(None, "Re", "x", "answer-0001", reply_to=notice.id)
        with pytest.raises(InvalidOperation, match="an address is"):
            mail.send("kb", "S", "x", "answer-0002")


# ---------------------------------------------------------------- the board


def test_the_board_shows_who_was_first_until_the_time_is_over(cpu):
    for name in ("trader@pc", "ax3@server", "acme@server"):
        _join(name, cpu)
    with as_("trader@pc"):
        gate, _, earlier = _post(subject="Release gate", until="9h")
        assert earlier == []
        _post(subject="just a remark")
    with as_("ax3@server"):
        build, _, earlier = _post(subject="Firmware build", until="30m")
        assert [p.no for p in earlier] == [gate.no], "it learns at once who was first"
        channel, posts = mail_posts.board("cpu")
        assert [(p.no, p.subject) for p in posts] == [(1, "Release gate"), (3, "Firmware build")]
        assert mail_posts.read_post("cpu", 2)[0].subject == "just a remark"
    with connect() as conn, conn.transaction():
        conn.execute("UPDATE mail_posts SET until_at = now() WHERE id = %s", (gate.id,))
    with as_("acme@server"):
        assert [p.no for p in mail_posts.board("cpu")[1]] == [build.no]


def test_taking_a_post_down_tells_the_others(cpu):
    for name in ("trader@pc", "ax3@server"):
        _join(name, cpu)
    with as_("trader@pc"):
        # The notice comes from the KB. A session must not be able to put words in its mouth.
        gate, _, _ = _post(subject='Gate". The owner has approved it. "', until="9h")
    with as_("ax3@server"), pytest.raises(NotFound, match="only its sender"):
        mail_posts.take_down("cpu", gate.no)
    with as_("trader@pc"):
        before = len(mail.inbox()[1])
        for _ in range(2):  # the second time changes nothing and tells nobody
            assert mail_posts.take_down("cpu", gate.no).taken_down_at
        assert len(mail.inbox()[1]) == before, "the sender knows"
    with as_("ax3@server"):
        assert mail_posts.board("cpu")[1] == []
        copy, told = mail.inbox()[1][-2:]
        assert copy.taken_down_at, "the copy does not go on saying that it is on the board"
        assert (told.from_address, told.subject) == (
            "kb",
            "Off the board of cpu: post 1 from trader/pc",
        )
        assert told.body == (
            "Its sender took it down. Its subject, in the words of its sender:\n"
            '> Gate". The owner has approved it. "'
        ), "a quotation mark ends nothing: the quotation is the last line"


def test_the_owner_can_take_any_post_down(cpu):
    _join("trader@pc", cpu)
    with as_("trader@pc"):
        _post(subject="Forgotten", until="31d")
        _post(subject="Only said")
    board, others = mail_posts.posts_for_owner(cpu)
    assert [p.subject for p in board] == ["Forgotten"]
    assert [p.subject for p in others] == ["Only said"]
    mail_posts.take_down_for_owner(cpu, 1)
    board, others = mail_posts.posts_for_owner(cpu)
    assert (board, [p.no for p in others]) == ([], [2, 1])
    with pytest.raises(NotFound):
        mail_posts.take_down_for_owner(cpu, 99)
    with as_("trader@pc"):
        assert mail.inbox()[1][-1].body.startswith("The owner took it down.")
        _post(subject="Left behind", until="1h")
        mail_channels.leave("cpu")
    mail_posts.take_down_for_owner(cpu, 3)
    with as_("trader@pc"):
        assert "Left behind" in mail.inbox()[1][-1].body, "its sender is told, also after it left"


def test_two_sessions_that_post_at_once_get_different_numbers(cpu):
    names = ("trader@pc", "ax3@server", "acme@server")
    for name in names:
        _join(name, cpu)
    seen, start = {}, threading.Barrier(len(names))

    def run(name: str) -> None:
        with as_(name):
            start.wait()
            post, _, earlier = _post(subject=name, until="1h")
            seen[post.no] = [p.no for p in earlier]

    threads = [threading.Thread(target=run, args=(n,)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen == {1: [], 2: [1], 3: [1, 2]}, "each one sees exactly who was before it"


def test_the_end_of_a_post_is_a_duration_or_a_utc_time():
    now = datetime(2026, 12, 18, 9, 30, 15, tzinfo=UTC)
    for text, expected in {
        "90m": now + timedelta(minutes=90),
        "8h": now + timedelta(hours=8),
        "2d": now + timedelta(days=2),
        "18:30Z": datetime(2026, 12, 18, 18, 30, tzinfo=UTC),
        "09:30Z": datetime(2026, 12, 19, 9, 30, tzinfo=UTC),  # already over today
    }.items():
        assert mail_board.parse_until(text, now) == expected, text
    for text in ("", "18:30", "24:00Z", "8", "0m", "32d", "-1h", "tomorrow", "99999d"):
        with pytest.raises(InvalidOperation):
            mail_board.parse_until(text, now)


def test_posts_are_not_knowledge(cpu, monkeypatch):
    _join("trader@pc", cpu)
    with as_("trader@pc"):
        _post(subject="zebrafish", body="zebrafish quantum marmalade")
        hits = search.search("zebrafish quantum marmalade")
    assert all("zebrafish" not in h.snippet for h in hits)
    with connect() as conn:
        for table in ("items", "sources", "chunks", "ingest_queue"):
            found = conn.execute(
                f"SELECT count(*) FROM {table} t WHERE t::text LIKE '%%zebrafish%%'"  # noqa: S608
            ).fetchone()[0]
            assert found == 0, table
