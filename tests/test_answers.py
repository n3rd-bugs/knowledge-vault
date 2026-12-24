"""What the owner answers in Claude Code's question dialogs becomes knowledge, word for word.

The dialogs have the shape of real ones (tests/test_session_records.py); the words are invented.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from kbcore import answers as store
from kbcore import db, ingest_queue, scope
from kbworker import answers
from tests.test_session_records import jsonl, tool_result, user

DATABASE = "Which database should acme use?"
SERVER = ("Postgres", "One server, backed up every night")
FILE = ("SQLite", "A file next to the service")
SAID_AT = "2026-12-22T09:30:00.000Z"

_n = iter(range(10**6))


def dialog(*asked, call: str = "toolu_1", at: str = SAID_AT, **more) -> dict:
    """The record of a dialog. Each question: ``(question, answer, (label, description), ...)``."""
    result = {
        "questions": [
            {"question": q, "options": [{"label": lb, "description": d} for lb, d in options]}
            for q, _answer, *options in asked
        ],
        "answers": {q: answer for q, answer, *_options in asked},
    }
    record = tool_result("Your questions have been answered.", toolUseResult=result)
    record["message"]["content"][0]["tool_use_id"] = call
    return record | {"timestamp": at, "uuid": f"uuid-{next(_n)}"} | more


def postgres(**more) -> dict:
    return dialog((DATABASE, "Postgres", SERVER, FILE), **more)


def sent(*records, by: str = "acme@desk", project: str = "acme", session: str = "1b2c") -> int:
    """A piece of a transcript in the queue, as the hook with that token sends it. The line in
    front makes each piece another one: the queue refuses the same text twice."""
    sender = scope.OWNER
    if by != "owner":
        own = frozenset({project})
        caps = scope.ROLE_CAPS["contributor"]
        sender = scope.Principal(by, read_projects=own, write_projects=own, caps=caps)
    lines = [r if isinstance(r, str) else jsonl(r) for r in (user(f"Go {next(_n)}"), *records)]
    with scope.use_principal(sender):
        qid = ingest_queue.enqueue(project, "".join(lines), source_uri=f"session:{session}").id
    assert qid is not None
    return qid


def rows(sql: str, *params) -> list[tuple]:
    with db.connect() as conn:
        return conn.execute(sql, params).fetchall()


def arrived_days_ago(qid: int, days: int) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET created_at = now() - make_interval(days => %s) WHERE id = %s",
            (days, qid),
        )


def the_only(found) -> store.Answer:
    (answer,) = found
    return answer


# --------------------------------------------------------------- what an answer is


def test_an_answer_is_read_from_the_queue_with_its_day_project_and_machine(kb):
    qid = sent(user("Which one?"), postgres(), project="acme", by="acme@desk")
    answer = the_only(answers.arrived(14))
    assert answer == store.Answer(
        queue_id=qid,
        project="acme",
        sent_by="acme@desk",
        given_at=datetime(2026, 12, 22, 9, 30, tzinfo=UTC),
        uri="dialog:toolu_1#1",
        quote=f"Question: {DATABASE}\nAnswer: Postgres\n(One server, backed up every night)",
        no_note="",
    )


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        (("What is the password of the test account?", "in the drawer of the desk"), "SECRET"),
        (("What is the password of the test account?", "correct-horse-7"), "SECRET"),
        (("Which token?", "ghp_" + "0" * 36), "SECRET"),
        (("Shall I go on?", "yes"), "GO_AHEAD"),
        (("Shall I go on?", "OK, go ahead."), "GO_AHEAD"),
        (("Shall I go on?", "Continue", ("Continue", ""), ("Stop", "")), "GO_AHEAD"),
        (("Shall I go on?", "\U0001f44d"), "GO_AHEAD"),
        (("How many?", "8"), "TOO_SHORT"),
        (("Shall I go on?", "no"), "TOO_SHORT"),
        # Kept all the same.
        (("Encrypt the backup?", "Yes", ("Yes", "With a second key"), ("No", "")), ""),
        (("Encrypt the backup?", "Go", ("Go", "With a second key")), ""),
        (("Encrypt the backup?", "Encrypt", ("Encrypt", "")), ""),
        (("Encrypt the backup?", "yes, but with a second key"), ""),
        (("What is the password for?", "Backup", ("Backup", "It opens the backup")), ""),
    ],
)
def test_what_is_worth_a_note_and_what_is_not(kb, asked, why):
    sent(dialog(asked))
    answer = the_only(answers.arrived(14))
    assert answer.no_note == (getattr(answers, why) if why else "")


def test_what_was_typed_beside_an_answer_counts(kb):
    """A note says what a bare yes does not, and it can hold a password like an answer."""
    good, bad = dialog(("Shall I go on?", "yes"), call="a"), dialog(("Which password?", "New one"))
    good["toolUseResult"]["annotations"] = {"Shall I go on?": {"notes": "but only until January"}}
    bad["toolUseResult"]["questions"][0]["options"] = [
        {"label": "New one", "description": "Set it"}
    ]
    bad["toolUseResult"]["annotations"] = {"Which password?": {"notes": "correct-horse-7"}}
    sent(good, bad)
    kept, refused = answers.arrived(14)
    assert kept.no_note == ""
    assert kept.quote.endswith("Answer: yes\nNote: but only until January")
    assert refused.no_note == answers.SECRET
    assert "horse" not in refused.quote


@pytest.mark.parametrize(
    "more",
    [
        {"permissionDecision": {"decision": "accept", "source": "hook"}},
        {"permissionDecision": {"decision": "accept", "source": "config"}},
        {"isSidechain": True},
    ],
)
def test_an_answer_that_no_person_gave_is_not_worth_a_note(kb, more):
    sent(postgres(**more))
    assert the_only(answers.arrived(14)).no_note == answers.NOBODY


@pytest.mark.parametrize("allowed", [None, "yes", {"source": "user_temporary"}, {"source": None}])
def test_an_answer_counts_as_a_person_s_unless_its_record_says_otherwise(kb, allowed):
    sent(postgres(permissionDecision=allowed))
    assert the_only(answers.arrived(14)).no_note == ""


def test_an_answer_is_known_by_the_id_of_its_call_or_else_of_its_record(kb):
    bare = postgres(uuid="u-1")
    del bare["message"]["content"][0]["tool_use_id"]
    nameless = postgres(uuid=None)
    nameless["message"] = None
    sent(
        dialog((DATABASE, "Postgres", SERVER), ("Who may deploy?", "only the owner")),
        bare,
        nameless,
    )
    found = list(answers.arrived(14))
    assert [a.uri for a in found] == ["dialog:toolu_1#1", "dialog:toolu_1#2", "dialog:u-1#1", ""]
    assert [a.no_note for a in found] == ["", "", "", answers.NO_ID]


@pytest.mark.parametrize("at", ["2126-12-22T09:30:00Z", "yesterday", None])
def test_the_clock_of_a_machine_cannot_date_an_answer_later_than_it_arrived(kb, at):
    qid = sent(postgres(at=at))
    arrived_days_ago(qid, 2)
    ((arrived_at,),) = rows("SELECT created_at FROM ingest_queue WHERE id = %s", qid)
    assert the_only(answers.arrived(14)).given_at == arrived_at


@pytest.mark.parametrize(
    ("sent_by", "name"),
    [
        ("acme@desk", "desk"),
        ("acme@Desk", "desk"),
        ("a@b@laptop", "laptop"),
        ("owner", "owner"),
        ("acme@owner", ""),
        ("desk", ""),
        ("acme@", ""),
        ("", ""),
    ],
)
def test_a_token_proves_the_machine_behind_the_at(sent_by, name):
    assert answers.machine(sent_by) == name


def test_a_copy_of_a_dialog_is_the_same_answer(kb):
    """A resent piece, a resumed or forked session and one that moved to another project repeat
    the record with a new uuid, but the call keeps its id."""
    first = sent(postgres())
    sent(user("more"), postgres())
    sent(postgres(sessionId="other", forkedFrom={"sessionId": "1b2c"}), session="other")
    sent(postgres(), project="globex", by="globex@desk", session="third")
    assert the_only(answers.arrived(14)).queue_id == first


def test_one_odd_record_costs_one_warning_and_no_other_answer(kb, monkeypatch, caplog):
    cut = jsonl(postgres(call="cut"))[:-40] + "\n"
    other = dialog((DATABASE, "Postgres"), call="other") | {"toolUseResult": {"answers": [1]}}
    sent(cut, other, postgres(call="odd"), postgres(call="good"))
    real = answers.answered

    def odd(result):
        if next(calls) == 1:
            raise RuntimeError("no such shape")
        return real(result)

    calls = iter(range(100))
    monkeypatch.setattr(answers, "answered", odd)
    with caplog.at_level(logging.WARNING, logger="kbworker.watcher"):
        assert the_only(answers.arrived(14)).uri == "dialog:good#1"
    assert [r.levelname for r in caplog.records] == ["WARNING"]


def test_only_sessions_are_read_and_only_the_last_days(kb, monkeypatch):
    monkeypatch.setattr(answers, "STEP", 2)
    old = sent(postgres(call="old"))
    arrived_days_ago(old, 15)
    ingest_queue.enqueue("acme", jsonl(postgres(call="memory")), kind="memory")
    for n in range(5):
        sent(user('The word "answers": stands here.'), *([postgres(call=f"c{n}")] if n % 2 else []))
    assert [a.uri for a in answers.arrived(14)] == ["dialog:c1#1", "dialog:c3#1"]
    assert "dialog:old#1" in {a.uri for a in answers.arrived(16)}
    assert store.last_id_before(14) == old


def test_a_token_cannot_read_the_queue(kb):
    guest = scope.Principal("acme@desk", read_projects=frozenset({"acme"}))
    with scope.use_principal(guest), pytest.raises(Exception, match="owner"):
        store.queued(0, 1)


# --------------------------------------------------------------- the command


def kb_answers(*args: str) -> str:
    from kbcli.main import app

    done = CliRunner().invoke(app, ["answers", *args])
    assert done.exit_code == 0, done.output
    return done.output


def everything() -> list[tuple]:
    counts = "SELECT " + ", ".join(
        f"(SELECT count(*) FROM {t})"
        for t in ("items", "sources", "chunks", "review_queue", "ingest_queue", "access_log")
    )
    return rows(counts) + rows("SELECT id, status, attempts, meta FROM ingest_queue ORDER BY id")


def test_the_command_lists_the_answers_and_changes_nothing(kb, tmp_path):
    sent(postgres(), dialog(("Shall I go on?", "yes"), call="b"), by="acme@desk")
    sent(dialog(("Who may deploy?", "only the owner"), call="c"), project="globex", by="pipeline")
    secret = "ghp_" + "0" * 36
    sent(dialog(("What is the password?", "in the drawer"), call="d"), by="owner")
    sent(dialog(("Which token?", f"take {secret}"), call="e"), by="owner")
    before, files = everything(), sorted(tmp_path.rglob("*"))
    text = kb_answers()
    assert text.startswith(
        "5 answers in 5 dialogs of the sessions that arrived in the last 14 days; "
        "2 can become a note\n"
        "     2  not: it holds a secret\n"
        "     1  not: it only says yes or go on\n"
        "\n"
        "2026-12-22  acme  desk  [can become a note]\n"
        "Question: Which database should acme use?\n"
        "Answer: Postgres\n"
        "(One server, backed up every night)\n"
        "\n"
        "2026-12-22  acme  desk  [no note: it only says yes or go on]\n"
        "Question: Shall I go on?\n"
        "Answer: yes\n"
        "\n"
        "2026-12-22  globex  pipeline (names no machine)  [can become a note]\n"
    )
    assert "acme  owner  [no note: it holds a secret]" in text
    assert "drawer" not in text and secret not in text
    assert (everything(), sorted(tmp_path.rglob("*"))) == (before, files)


def test_the_command_can_look_at_one_project_and_further_back(kb):
    old = sent(postgres(call="old"))
    arrived_days_ago(old, 20)
    sent(dialog(("Who may deploy?", "only the owner")), project="globex", by="globex@desk")
    assert kb_answers("--project", "acme").startswith("0 answers in 0 dialogs")
    assert "Postgres" in kb_answers("--project", "acme", "--days", "30")
    assert "only the owner" in kb_answers("-p", "globex")


def test_an_answer_that_was_stored_before_a_rule_existed_is_masked(kb):
    """The queue holds a text as the rules of its day left it."""
    qid = sent(dialog(("Which token?", "take PLACEHOLDER of the bot", ("x", "y"))))
    with db.transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET content = replace(content, 'PLACEHOLDER', %s) WHERE id = %s",
            ("ghp_" + "0" * 36, qid),
        )
    text = kb_answers()
    assert "0" * 36 not in text
    assert "[no note: it holds a secret]" in text
