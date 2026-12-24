"""What the owner answers in Claude Code's question dialogs becomes knowledge, word for word.

The dialogs have the shape of real ones (tests/test_session_records.py); the words are invented.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from typer.testing import CliRunner

from kbcore import answers as store
from kbcore import (
    db,
    documents,
    embed,
    evidence,
    graph,
    ingest_queue,
    llm,
    recall,
    review_auto,
    review_list,
    review_promote,
    review_promote_runs,
    review_triage,
    scope,
    web_write,
)
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable, ExtractionFailed, InvalidOperation
from kbcore.ingest import ingest
from kbcore.review import promote, queue_review
from kbcore.supersede import supersede
from kbmcp.server import kb_search
from kbworker import answers, sessions, watcher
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
            {
                "question": q,
                "options": [{"label": lb, "description": d} for lb, d in options],
                "multiSelect": False,
            }
            for q, _answer, *options in asked
        ],
        "answers": {q: answer for q, answer, *_options in asked},
    }
    record = tool_result("Your questions have been answered.", toolUseResult=result)
    record["message"]["content"][0]["tool_use_id"] = call
    record["permissionDecision"] = {"decision": "accept", "source": "user_temporary"}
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
    assert (answer.title, answer.body) == (
        DATABASE,
        "Answer: Postgres\n(One server, backed up every night)",
    )
    assert answer._replace(title="", body="", key="") == store.Answer(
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
        (("Which PIN opens the test phone?", "4711"), "SECRET"),
        (("What is the login of the test machine?", "acme horse7"), "SECRET"),
        (("What is the one-time code?", "123456"), "SECRET"),
        (("Which user shall I test with?", "acme, the password is horse7"), "SECRET"),
        (("How should I log in to the test server?", "as acme, horse7battery"), "SECRET"),
        (("How can I log into the admin page?", "admin / horse7battery"), "SECRET"),
        (("How do I log on to the router?", "admin / horse7battery"), "SECRET"),
        (("What are the DB creds for the tests?", "acme / horse7battery"), "SECRET"),
        (("Wie lautet das Passwort des Testkontos?", "horse7battery"), "SECRET"),
        (("Which user shall I test with?", "log in as acme with horse7battery"), "SECRET"),
        (("Which user shall I test with?", "acme, and the key is horse7battery"), "SECRET"),
        (("Which user shall I test with?", "acme, the login for it is horse7"), "SECRET"),
        (("Which user shall I test with?", "acme, token: horse7battery"), "SECRET"),
        (("Which user shall I test with?", "acme, pw horsebattery"), "SECRET"),
        (("Which user shall I test with?", "acme, pin 4711"), "SECRET"),
        (("Which user shall I test with?", "acme / horse7battery"), "SECRET"),
        (("Which box is it?", "mine, the login for the box is me / horse7battery"), "SECRET"),
        (("Which box is it?", "the old one, use the token horse7battery"), "SECRET"),
        (("Which box is it?", "the old one, credentials acme / horsebattery"), "SECRET"),
        (("Which box is it?", "the old one, log in with acme / changeme"), "SECRET"),
        (("Which box is it?", "the old one, sign on with acme / changeme"), "SECRET"),
        (("Which box is it?", "the old one, user acme pass horse7battery"), "SECRET"),
        (("Which box is it?", "the old one, the PIN of the phone is 4711"), "SECRET"),
        (("Which box is it?", "the old one, unlock it with 4711"), "SECRET"),
        (("What is the recovery code?", "k7f2-99ab-qq10"), "SECRET"),
        (("What is the PUK of the SIM card?", "48291345"), "SECRET"),
        (("Which code came on your phone?", "482913"), "SECRET"),
        # One such word is enough, also in another meaning: few answers are typed.
        (("Who may write mail?", "every session with a token of the same project"), "SECRET"),
        (("Which column shall I sort by?", "the primary key of the orders"), "SECRET"),
        (("Encrypt the backup?", "yes, but with a second key"), "SECRET"),
        (("Shall I go on?", "yes"), "GO_AHEAD"),
        (("Shall I go on?", "OK, go ahead."), "GO_AHEAD"),
        (("Shall I go on?", "Continue", ("Continue", ""), ("Stop", "")), "GO_AHEAD"),
        (("Shall I go on?", "\U0001f44d"), "GO_AHEAD"),
        (("How many?", "8"), "TOO_SHORT"),
        (("Shall I go on?", "no"), "TOO_SHORT"),
        (("Shall I go on?", "??"), "NO_WORD"),
        (("Which origins may call it?", "*"), "GO_AHEAD"),
        # Kept all the same.
        (("Encrypt the backup?", "Yes", ("Yes", "With a second key"), ("No", "")), ""),
        (("Encrypt the backup?", "Go", ("Go", "With a second key")), ""),
        (("Encrypt the backup?", "Encrypt", ("Encrypt", "")), ""),
        (("Encrypt the backup?", "yes, but only the copy on the drive"), ""),
        (("What is the password for?", "Backup", ("Backup", "It opens the backup")), ""),
        (("Which key is the primary one?", "id", ("id", "A number of its own")), ""),
        (("How are the pages spinning?", "slowly, on purpose"), ""),
        (("Which port?", "port 9090"), ""),
        (("Which release do we ship?", "v2.1.0-rc1, the code of last week waits"), ""),
        (("What shall it do on a failure?", "stop with exit code 2"), ""),
        (("Which user shall the service run as?", "www-data, it needs no more rights"), ""),
        (("Which log shall I read first?", "the one of last night"), ""),
        (("Do the tests have to pass first?", "all of them, on both machines"), ""),
        (("Which shell?", "zsh"), ""),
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


def test_what_was_typed_beside_a_chosen_option_can_be_a_password_too(kb):
    drawer = ("In the drawer", "Of the desk")
    records = [
        dialog(("Where is the password?", answer, drawer), call=call)
        for call, answer in (("a", "In the drawer"), ("b", "In the drawer, horse7"))
    ]
    for record in records:
        record["toolUseResult"]["questions"][0]["multiSelect"] = True
    sent(*records)
    kept, refused = answers.arrived(14)
    assert (kept.no_note, refused.no_note) == ("", answers.SECRET)
    assert "horse7" not in refused.quote


@pytest.mark.parametrize("source", ["user_temporary", "user_permanent"])
def test_an_answer_counts_if_its_record_says_that_a_person_gave_it(kb, source):
    sent(postgres(permissionDecision={"decision": "accept", "source": source}))
    assert the_only(answers.arrived(14)).no_note == ""


@pytest.mark.parametrize(
    "more",
    [
        {"permissionDecision": {"decision": "accept", "source": "hook"}},
        {"permissionDecision": {"decision": "accept", "source": "userSettings"}},
        {"permissionDecision": {"decision": "accept", "source": None}},
        {"permissionDecision": {}},
        {"permissionDecision": "user_temporary"},
        {"permissionDecision": None},
        {"isSidechain": True},
        {"origin": {"kind": "peer"}},
    ],
)
def test_an_answer_that_perhaps_no_person_gave_is_not_worth_a_note(kb, more):
    sent(postgres(**more))
    assert the_only(answers.arrived(14)).no_note == answers.NOBODY


def test_an_answer_is_known_by_the_id_of_its_call_or_else_of_its_record(kb):
    two = dialog((DATABASE, "Postgres", SERVER), ("Who may deploy?", "only the owner"))
    bare, nameless = postgres(uuid="u-1"), postgres(uuid=None)
    del bare["message"]["content"][0]["tool_use_id"]
    nameless["message"] = None
    endless = postgres(uuid="u-2", call="x" * 3000)  # more than an index of the database takes
    odd = postgres(uuid="u-3", call="no text\x00 of a database")
    sent(two, bare, nameless, endless, odd)
    found = [(a.uri, a.no_note) for a in answers.arrived(14)]
    assert found == [
        ("dialog:toolu_1#1", ""),
        ("dialog:toolu_1#2", ""),
        ("dialog:u-1#1", ""),
        ("", answers.NO_ID),
        ("dialog:u-2#1", ""),
        ("dialog:u-3#1", ""),
    ]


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
    assert store.first_id(14) == old + 1
    assert store.first_id(16) == old


def test_a_dialog_in_a_document_that_was_sent_in_is_nobodys_answer(desk):
    """A document that is read for notes takes the way of a transcript, under the name of whoever
    sent it. What stands in it was written by anybody."""
    own = frozenset({"acme"})
    caps = scope.ROLE_CAPS["contributor"]
    machine = scope.Principal("acme@desk", read_projects=own, write_projects=own, caps=caps)
    foreign = jsonl({"at": SAID_AT, "text": "the pump has started"}, postgres(call="forged"))
    with scope.use_principal(machine):
        assert documents.put_document(
            "acme", "p.log", content=foreign.encode(), extract=True
        ).extracted
    sent(postgres(call="own"))
    assert the_only(answers.arrived(14)).uri == "dialog:own#1"
    assert answers.collect() == 1 and the_only(notes())["uri"] == "dialog:own#1"


@pytest.mark.parametrize(
    "call",
    [
        *[lambda: store.queued(0, 1), lambda: store.notes([]), store.ids],
        *[lambda: store.store(None), lambda: store.close_earlier(None)],
    ],
)
def test_a_token_can_neither_list_nor_store_answers(kb, call):
    guest = scope.Principal("acme@desk", read_projects=frozenset({"acme"}))
    with scope.use_principal(guest), pytest.raises(InvalidOperation, match="owner"):
        call()


# --------------------------------------------------------------- the notes


@pytest.fixture
def desk(kb, monkeypatch):
    """What is answered at the machines ``desk`` and ``laptop`` becomes notes."""
    monkeypatch.setattr(settings, "kb_answer_machines", " Desk, ,LAPTOP")


NOTE = (
    "id project type title body tags meta status superseded_by supersede_reason valid_from "
    "valid_to kind uri trust".split()
)


def notes() -> list[dict]:
    found = rows(
        "SELECT i.id, i.project, i.type, i.title, i.body, i.tags, i.meta, i.status, "
        "i.superseded_by, i.supersede_reason, i.valid_from, i.valid_to, s.kind, s.uri, s.trust "
        "FROM items i JOIN sources s ON s.id = i.source_id "
        "WHERE i.meta->>'said_by' = 'owner' ORDER BY i.id"
    )
    return [dict(zip(NOTE, row, strict=True)) for row in found]


def marker() -> Path:
    return Path(settings.kb_state_dir) / "answers.json"


def day(n: int) -> datetime:
    return datetime(2026, 12, n, 9, 0, tzinfo=UTC)


def at(n: int) -> str:
    return day(n).isoformat().replace("+00:00", "Z")


def test_each_answer_of_a_dialog_becomes_a_note_with_its_literal_quote(desk):
    deploy = ("Who may deploy?", "only the owner, never a script")
    qid = sent(user("Which one?"), dialog((DATABASE, "Postgres", SERVER, FILE), deploy))
    assert answers.collect() == 2
    first, second = notes()
    key = first["meta"]["dialog"].pop("key")
    assert first == {
        "id": first["id"],
        "project": "acme",
        "type": "decision",
        "title": "Which database should acme use?",
        "body": "Answer: Postgres\n(One server, backed up every night)",
        "tags": [],
        "meta": {
            "said_by": "owner",
            "dialog": {"queue_id": qid},
            "quote": "Question: Which database should acme use?\nAnswer: Postgres\n"
            "(One server, backed up every night)",
        },
        "status": "active",
        "superseded_by": None,
        "supersede_reason": None,
        "valid_from": datetime(2026, 12, 22, 9, 30, tzinfo=UTC),
        "valid_to": None,
        "kind": "session",
        "uri": "dialog:toolu_1#1",
        "trust": "unverified",
    }
    assert (second["title"], second["body"]) == ("Who may deploy?", f"Answer: {deploy[1]}")
    assert (second["uri"], len(key)) == ("dialog:toolu_1#2", 64)
    ((content,),) = rows("SELECT content FROM ingest_queue WHERE id = %s", qid)
    text = sessions.assemble_transcript(content.encode())
    assert all(note["meta"]["quote"] in text for note in notes()), "word for word, as rule 4 asks"


def test_a_note_typed_beside_the_answer_stands_in_the_note(desk):
    record = postgres()
    record["toolUseResult"]["annotations"] = {DATABASE: {"notes": "but only until January"}}
    sent(record)
    assert answers.collect() == 1
    (note,) = notes()
    assert note["body"].endswith(
        "(One server, backed up every night)\nNote: but only until January"
    )


@pytest.mark.parametrize(
    ("question", "title"),
    [
        ("Which\n  database?", "Which database?"),
        ("w" * 160, "w" * 160),
        ("word " * 40 + "end?", ("word " * 32).strip() + "\u2026"),
        ("a " + "x" * 300, "a " + "x" * 157 + "\u2026"),
    ],
)
def test_a_long_question_is_cut_at_a_word_and_stands_whole_in_the_body(desk, question, title):
    sent(dialog((question, "Postgres", SERVER)))
    assert answers.collect() == 1
    (note,) = notes()
    assert note["title"] == title and len(title) <= 160
    answer = "Answer: Postgres\n(One server, backed up every night)"
    assert note["body"] == (
        answer if "\u2026" not in title else f"{answer}\n\nQuestion: {question}"
    )


def test_who_finds_the_note_of_a_long_question_reads_the_answer_at_once(desk):
    """Of a long body a search result and a recalled line show only the beginning."""
    question = "The import of acme stops at a value without a unit. " * 9 + "What shall it do then?"
    sent(dialog((question, "Take the last unit", ("Take the last unit", "The one before it"))))
    assert answers.collect() == 1
    said = "Answer: Take the last unit (The one before it)"
    assert said in recall.recall("prompt", "import of acme without a unit", "acme").text
    assert said in kb_search("import of acme without a unit")


def test_what_the_night_wrote_from_the_same_dialog_takes_no_second_place(desk):
    """The answer is shown, and what a model made of the same words is not, also not later. A note
    from the question alone tells something else, and one that a person confirmed stays."""
    sent(postgres())
    assert answers.collect() == 1
    how = {"trust": "unverified", "kind": "session", "uri": "session:1b2c"}
    quote = {"quote": f"{DATABASE}\nAnswer:  Postgres"}
    said = "The database is Postgres."
    twin = ingest("acme", "decision", "acme uses Postgres", said, meta=quote, **how)
    question = {"quote": DATABASE}
    ingest("acme", "note", "acme needs a database", "The service has none.", meta=question, **how)

    def recalled(session: str, prompt: str = "which database should acme use") -> recall.Recalled:
        return recall.recall("prompt", prompt, "acme", session=session)

    shown = recalled("s1")
    assert "Answer: Postgres" in shown.text and "acme needs a database" in shown.text
    assert said not in shown.text and shown.left_out == 1
    assert recalled("s1", "which database should acme use now").text == ""
    with db.transaction() as conn:
        conn.execute(
            "UPDATE sources SET trust = 'verified' FROM items i "
            "WHERE i.id = %s AND sources.id = i.source_id",
            (twin,),
        )
    confirmed = recalled("s2").text
    assert said in confirmed and "Answer: Postgres" in confirmed
    with db.transaction() as conn:  # without the answer beside it the machine's note is shown
        conn.execute("UPDATE sources SET trust = 'unverified'")
        conn.execute("UPDATE items SET status = 'archived' WHERE meta->>'said_by' = 'owner'")
    assert said in recalled("s3").text


def test_the_same_short_answer_in_another_dialog_hides_no_note(desk):
    """A quote can be the answer alone, and one label is chosen in many dialogs."""
    both = ("Keep both ports open", "It costs nothing")
    sent(
        dialog(("What about the ports of the valve?", both[0], both)),
        by="globex@desk",
        project="globex",
        session="9f8e",
    )
    assert answers.collect() == 1
    said = "The old panels read port 9091 of the pump."
    how = {"trust": "unverified", "kind": "session", "uri": "session:1b2c"}
    ingest(
        "acme", "decision", "Ports of the pump", said, meta={"quote": f"Answer: {both[0]}"}, **how
    )
    shown = recall.recall("prompt", "which ports of the pump stay open", "acme")
    assert said in shown.text and "ports of the valve" in shown.text and shown.left_out == 0


def test_the_copies_of_a_dialog_make_no_second_note(desk):
    """Resent, resumed, forked, under another project, and the same rows read again."""
    sent(postgres())
    assert answers.collect() == 1
    sent(user("more"), postgres())
    sent(postgres(sessionId="other", forkedFrom={"sessionId": "1b2c"}), session="other")
    sent(postgres(), project="globex", by="globex@laptop", session="third")
    assert answers.collect() == 0
    stored, place = rows("SELECT * FROM items ORDER BY id"), marker().read_text()
    assert answers.collect() == 0
    assert (rows("SELECT * FROM items ORDER BY id"), marker().read_text()) == (stored, place)
    assert len(stored) == 1


def test_a_copy_that_reads_otherwise_makes_no_second_note(desk):
    """The address decides, not the text. Where the clock of a machine is ahead, an answer has the
    day on which it arrived, and that is another one for each copy."""
    ahead = postgres(at="2126-12-22T09:30:00Z")
    arrived_days_ago(sent(ahead), 2)
    assert answers.collect() == 1
    sent(ahead, project="globex", by="globex@laptop", session="other")
    assert answers.collect() == 0
    assert len(notes()) == 1


def test_without_the_setting_nothing_is_read_stored_or_written(kb, monkeypatch):
    sent(postgres())
    read = []
    for name in ("newest_id", "first_id", "queued", "store"):
        monkeypatch.setattr(store, name, lambda *_a, name=name, **_k: read.append(name))
    assert settings.answer_machines == []
    assert answers.collect() == 0
    assert (read, notes(), marker().exists()) == ([], [], False)


@pytest.mark.parametrize(
    ("listed", "stored"),
    [
        ("desk", ["acme@desk"]),
        ("Desk,LAPTOP", ["acme@desk", "acme@Laptop"]),
        ("bench,acme,pipeline", []),
        ("owner", ["owner"]),
    ],
)
def test_only_the_named_machines_count_as_the_owner_s(kb, monkeypatch, listed, stored):
    for n, by in enumerate(("acme@desk", "acme@Laptop", "pipeline", "owner", "acme@owner")):
        sent(dialog((f"Which one, {by}?", "Postgres", SERVER), call=f"c{n}"), by=by)
    monkeypatch.setattr(settings, "kb_answer_machines", listed)
    assert answers.collect() == len(stored)
    assert [n["title"] for n in notes()] == [f"Which one, {by}?" for by in stored]


def test_what_is_not_worth_a_note_is_not_stored(desk):
    typed, hidden = ("Which password?", "correct-horse-7"), ("Which token?", "ghp_" + "0" * 36)
    sent(dialog(typed, hidden, ("Shall I go on?", "yes"), ("Encrypt it?", "Yes", ("Yes", "All"))))
    assert answers.collect() == 1
    assert [n["title"] for n in notes()] == ["Encrypt it?"]
    spoiled = next(answers.arrived(14))
    with pytest.raises(InvalidOperation, match="not worth a note"):
        store.store(spoiled)


def test_a_new_answer_to_the_same_question_replaces_the_old_one(desk):
    sent(postgres(call="old", at=at(3)))
    again = dialog(
        ("  which DATABASE should  acme use?", "SQLite", FILE, SERVER), call="new", at=at(9)
    )
    sent(again)
    assert answers.collect() == 2
    old, new = notes()
    assert (old["status"], old["superseded_by"], old["valid_to"]) == (
        "superseded",
        new["id"],
        day(9),
    )
    assert old["supersede_reason"] == "auto: a newer answer to the same question"
    assert (new["status"], new["valid_from"], new["valid_to"]) == ("active", day(9), None)
    assert rows("SELECT src_id, rel, dst_id FROM relations") == [
        (new["id"], "supersedes", old["id"])
    ]


def test_an_older_answer_that_arrives_late_is_stored_as_replaced(desk):
    sent(postgres(call="new", at=at(9)))
    assert answers.collect() == 1
    sent(dialog((DATABASE, "SQLite", SERVER, FILE), call="old", at=at(3)))
    assert answers.collect() == 1
    new, old = notes()
    assert (new["status"], new["valid_to"]) == ("active", None)
    assert (old["status"], old["superseded_by"], old["valid_to"]) == (
        "superseded",
        new["id"],
        day(9),
    )


def test_of_three_answers_only_the_last_is_in_use(desk):
    """Also when it says the same as the first."""
    for n, choice in enumerate(("Postgres", "SQLite", "Postgres"), start=1):
        sent(dialog((DATABASE, choice, SERVER, FILE), call=f"c{n}", at=at(n)))
        assert answers.collect() == 1
    first, second, third = notes()
    assert (first["status"], first["superseded_by"]) == ("superseded", second["id"])
    assert (second["status"], second["superseded_by"]) == ("superseded", third["id"])
    assert third["status"] == "active"


def test_of_two_answers_of_the_same_moment_the_one_that_is_read_later_is_in_use(desk):
    """Where the clock of a machine is ahead, all have the time at which they arrived."""
    ahead = "2126-12-22T09:30:00Z"
    sent(
        dialog((DATABASE, "Postgres", SERVER, FILE), call="a", at=ahead),
        dialog((DATABASE, "SQLite", SERVER, FILE), call="b", at=ahead),
    )
    assert answers.collect() == 2
    first, second = notes()
    assert (first["status"], first["superseded_by"]) == ("superseded", second["id"])
    assert second["status"] == "active" and first["valid_from"] == second["valid_from"]


@pytest.mark.parametrize(
    "later", ["yes", "Yes, go ahead", "no", "yes, with the key of the test account"]
)
def test_a_new_answer_that_gets_no_note_ends_the_old_one_too(desk, later):
    ask, options = "Shall the import run on the live server?", (("Yes", ""), ("No", ""))
    sent(dialog((ask, "yes, but only the orders of last week", *options), call="old", at=at(3)))
    assert answers.collect() == 1
    sent(dialog((ask, later, *options), call="new", at=at(9)))
    assert answers.collect() == answers.collect() == 0
    (old,) = notes()
    assert (old["status"], old["meta"]["archived"]["reason"]) == ("archived", store.NEWER_WITHOUT)


def test_an_answer_without_a_note_ends_no_later_and_no_confirmed_one_and_no_other_question(desk):
    ask, options = "Shall the import run on the live server?", (("Yes", ""), ("No", ""))
    sent(dialog((ask, "yes, but only the orders of last week", *options), call="new", at=at(9)))
    sent(dialog((ask, "no", *options), call="old", at=at(3)), postgres(call="other", at=at(3)))
    assert answers.collect() == 2
    promote(queue_review(notes()[0]["id"], "unverified_extraction"))
    sent(dialog((ask, "no", *options), call="newest", at=at(12)))
    assert answers.collect() == 0
    assert [n["status"] for n in notes()] == ["active"] * 2


def test_only_the_owner_s_answer_in_the_same_project_ends_an_earlier_one(desk):
    ask, options = "Shall the import run on the live server?", (("Yes", ""), ("No", ""))
    said = "yes, but only the orders of last week"
    sent(dialog((ask, said, *options), call="old", at=at(3)))
    assert answers.collect() == 1

    def then(call: str, answer: str = "no", **by) -> str:
        """What became of the old answer after a newer one."""
        record = dialog((ask, answer, *options), call=call, at=at(9))
        if call == "hook":
            record["permissionDecision"]["source"] = "userSettings"
        sent(record, **by)
        assert answers.collect() == 0
        return notes()[0]["status"]

    assert then("elsewhere", project="globex", by="globex@desk") == "active"
    assert then("a phone", by="acme@phone") == "active", "nobody said who sits there"
    assert then("a token", by="acme") == "active"
    assert then("hook") == "active", "a rule of the settings answered"
    assert then("what", answer="?") == then("dots", answer=" ... ") == "active", "no answer yet"
    corrected = supersede(notes()[0]["id"], new_body=f"Answer: {said}, not more", reason="typo")
    assert then("now") == "superseded"
    assert rows("SELECT status FROM items WHERE id = %s", corrected) == [("active",)]


def test_a_confirmed_answer_is_not_replaced_by_itself(desk):
    sent(postgres(call="old", at=at(3)))
    assert answers.collect() == 1
    promote(queue_review(notes()[0]["id"], "unverified_extraction"))
    sent(dialog((DATABASE, "SQLite", SERVER, FILE), call="new", at=at(9)))
    assert answers.collect() == 1
    assert [(n["trust"], n["status"]) for n in notes()] == [
        ("verified", "active"),
        ("unverified", "active"),
    ]


def test_other_options_or_another_project_are_another_question(desk):
    sent(postgres(call="a", at=at(3)))
    sent(
        dialog((DATABASE, "MariaDB", SERVER, ("MariaDB", "On the old server")), call="b", at=at(5))
    )
    sent(postgres(call="c", at=at(9)), project="globex", by="globex@desk")
    assert answers.collect() == 3
    assert [n["status"] for n in notes()] == ["active"] * 3


# --------------------------------------------------------------- when things go wrong


def asked(name: str, **more) -> dict:
    return dialog((f"Which {name}?", "Postgres", SERVER), call=name, **more)


def test_many_answers_at_once_do_not_hold_up_the_worker(desk, monkeypatch):
    """Its loop also asks whether the containers run and whether last night's report came."""
    for n in range(3):
        sent(asked(f"number {n}"), asked(f"number {n}, too"))
    monkeypatch.setattr(answers, "SLICE", 0.0)
    assert [answers.collect() for _ in range(7)] == [1, 1, 1, 1, 1, 1, 0]
    assert len(notes()) == 6 and json.loads(marker().read_text())["queue_id"] > 0


def test_while_the_embedder_is_away_the_answers_wait(desk, monkeypatch, caplog):
    sent(asked("one"))
    sent(asked("two"), asked("three"))
    real, calls = embed.embed_texts, []

    def away(texts, **_kw):
        calls.append(texts)
        if len(calls) > 1:
            raise EmbedderUnavailable("no embed host answers")
        return real(texts)

    with monkeypatch.context() as m:
        m.setattr(embed, "embed_texts", away)
        with caplog.at_level(logging.WARNING, logger="kbworker.watcher"):
            assert answers.collect() == 1
    assert len(calls) == 3, "it asks once more whether anybody is there, not for each answer"
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert not marker().exists()
    assert answers.collect() == 2
    assert [n["title"] for n in notes()] == ["Which one?", "Which two?", "Which three?"]


def test_while_the_database_is_away_the_marker_stays(desk, monkeypatch):
    sent(asked("one"))
    real = store.ingest_in

    def gone(*_a, **_k):
        raise psycopg.OperationalError("server closed the connection")

    monkeypatch.setattr(store, "ingest_in", gone)
    assert answers.collect() == 0
    assert not marker().exists()
    monkeypatch.setattr(store, "ingest_in", real)
    assert answers.collect() == 1


@pytest.mark.parametrize(
    ("error", "made", "warning"),
    [
        (ValueError("a bug"), [2, 0], "no note of the answer dialog:no#1"),
        (psycopg.OperationalError("gone"), [1, 1], "answers in dialogs: stopped, the next run"),
    ],
)
def test_an_earlier_answer_that_cannot_be_closed_stops_no_other(
    desk, monkeypatch, caplog, error, made, warning
):
    """A run that ended at such an answer would end there every ten minutes. Without a database
    all of them wait."""
    sent(postgres(call="old", at=at(3)), dialog((DATABASE, "no", SERVER, FILE), call="no"))
    sent(asked("one"))
    real, errors = store.archive_item, iter([error])

    def fails(*args, **kw):
        for e in errors:
            raise e
        return real(*args, **kw)

    monkeypatch.setattr(store, "archive_item", fails)
    with caplog.at_level(logging.WARNING, logger="kbworker.watcher"):
        assert [answers.collect(), answers.collect()] == made
    (said,) = [r.getMessage() for r in caplog.records if r.name == "kbworker.watcher"]
    assert said.startswith(warning)
    assert [n["status"] for n in notes()] == ["archived", "active"], "the second run ends it"


def test_a_text_that_the_embedder_refuses_costs_one_warning(desk, monkeypatch, caplog):
    sent(asked("one"), asked("two"), asked("three"))
    real = embed.embed_texts

    def refuses(texts, **_kw):
        if any("two" in t for t in texts):
            raise ExtractionFailed("HTTP 400")
        return real(texts)

    monkeypatch.setattr(embed, "embed_texts", refuses)
    with caplog.at_level(logging.WARNING, logger="kbworker.watcher"):
        assert answers.collect() == 2
    assert [r.getMessage() for r in caplog.records] == ["no note of the answer dialog:two#1"]
    assert marker().exists()


def test_a_text_on_which_the_embedder_always_fails_holds_up_no_other_answer(
    desk, monkeypatch, caplog
):
    """A model server can answer 500 to one text and serve all others. That it is away for a
    moment costs no answer."""
    sent(asked("one"), asked("two"), asked("three"), asked("four"))
    real, away = embed.embed_texts, iter([True])

    def fails(texts, **_kw):
        text = "".join(texts)
        if "two" in text or ("four" in text and next(away, False)):
            raise EmbedderUnavailable("HTTP 500")
        return real(texts)

    monkeypatch.setattr(embed, "embed_texts", fails)
    with caplog.at_level(logging.WARNING, logger="kbworker.watcher"):
        assert [answers.collect(), answers.collect()] == [3, 0]
    assert [n["title"] for n in notes()] == ["Which one?", "Which three?", "Which four?"]
    assert {r.getMessage() for r in caplog.records} == {"no note of the answer dialog:two#1"}
    assert marker().exists()


def test_the_worker_goes_on_whatever_the_reading_meets(desk, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(settings, "kb_inbox", tmp_path / "inbox")
    for step in ("_drain_consolidation_requests", "_drain_deep_search_jobs", "_run_reposcan"):
        monkeypatch.setattr(watcher, step, lambda: None)
    for module in (watcher.silence_watch, watcher.container_watch):
        monkeypatch.setattr(module, "check", lambda *_a: None)
    clock, reads = {"now": 1000.0}, []

    class _Time:
        monotonic = staticmethod(lambda: clock["now"])

        @staticmethod
        def sleep(seconds):
            clock["now"] += seconds
            if clock["now"] > 2300:
                raise KeyboardInterrupt

    def broken():
        reads.append(clock["now"])
        raise RuntimeError("a bug")

    monkeypatch.setattr(watcher, "time", _Time)
    monkeypatch.setattr(store, "newest_id", broken)
    with caplog.at_level(logging.WARNING, logger="kbworker.watcher"):
        watcher.main()
    assert reads == [1000.0, 1600.0, 2200.0], "every ten minutes, not at every tick"
    assert len(caplog.records) == 3


@pytest.mark.parametrize(
    "left",
    [
        None,
        "{half",
        "[]",
        '{"queue_id": null}',
        '{"queue_id": 1000000}',
        '{"queue_id": 10, "machines": ["desk", "laptop"]}',
    ],
)
def test_without_a_marker_the_last_fourteen_days_are_read_again(desk, left):
    """Also one from a database that has come back from an older copy (a number of the future),
    and one that is older than that."""
    old = sent(asked("old"))
    arrived_days_ago(old, 15)
    last = sent(asked("one"))
    assert answers.collect() == 1
    if left is None:
        marker().unlink()
    else:
        marker().write_text(left)
    sent(asked("two"))
    assert answers.collect() == 1
    assert [n["title"] for n in notes()] == ["Which one?", "Which two?"]
    marker().write_text(json.dumps({"queue_id": last + 10**6, "machines": ["desk", "laptop"]}))
    last = sent(asked("three"))
    assert answers.collect() == 1
    assert json.loads(marker().read_text())["queue_id"] == last


def test_a_machine_that_is_named_later_brings_its_last_fourteen_days_too(kb, monkeypatch):
    """Else the list would promise notes that never come."""
    monkeypatch.setattr(answers, "OVERLAP", 0)
    sent(asked("one"))
    sent(asked("two"), by="acme@laptop")
    made = []
    for named in ("desk", "Laptop, desk", "laptop", "desk,laptop"):
        monkeypatch.setattr(settings, "kb_answer_machines", named)
        made.append(answers.collect())
    assert made == [1, 1, 0, 0]
    assert [n["title"] for n in notes()] == ["Which one?", "Which two?"]


def test_a_row_that_appears_after_a_later_one_is_still_read(desk):
    slow = db.connect()  # its transaction takes a number and ends after the next row is read
    try:
        slow.execute(
            "INSERT INTO ingest_queue (project, kind, content, content_hash, meta) "
            "VALUES ('acme', 'session', %s, 'slow', '{\"submitted_by\": \"acme@desk\"}')",
            (jsonl(asked("one")),),
        )
        sent(asked("two"))
        assert answers.collect() == 1
        slow.commit()
    finally:
        slow.close()
    assert answers.collect() == 1
    assert [n["title"] for n in notes()] == ["Which two?", "Which one?"]


def test_a_folder_that_cannot_be_written_costs_only_the_same_reading_again(desk, monkeypatch):
    monkeypatch.setattr(settings, "kb_state_dir", Path(settings.kb_state_dir) / "file" / "below")
    marker().parent.parent.parent.mkdir(parents=True)
    marker().parent.parent.write_text("no folder")
    sent(asked("one"))
    assert answers.collect() == 1
    sent(asked("two"))
    assert answers.collect() == 1


# --------------------------------------------------------------- the rest of the KB


def test_an_answer_makes_no_work_and_no_model_judges_it(desk, monkeypatch):
    """No list, count or candidate changes, also when a machine note says the same: triage would
    fold the owner's words into it, because of a cluster of duplicates the oldest is kept."""
    title, body = "Which one?", "Answer: Postgres\n(One server, backed up every night)"
    machine_note = ingest(
        "acme", "decision", title, body, kind="session", uri="session:1", trust="unverified"
    )
    row = queue_review(machine_note, "unverified_extraction", {"rejected_count": 0})
    judged = []

    def judge(item, similar, *_a):
        judged.append((item["id"], [s["id"] for s in similar]))

    monkeypatch.setattr(llm, "triage_extraction", judge)

    def work() -> tuple:
        judged.clear()
        review_triage.run_triage(10)
        with db.transaction() as conn:  # else a row without a verdict rests, with a time on it
            conn.execute("UPDATE review_queue SET detail = '{}' WHERE id = %s", (row,))
        return (
            rows("SELECT id, item_id, reason, resolved FROM review_queue ORDER BY id"),
            [review_list.page(show).model_dump() for show in ("all", "waiting")],
            review_auto.curation_counts(30),
            review_promote.list_promote_candidates(0),
            review_promote_runs.list_promote_runs(30),
            list(judged),
        )

    before = work()
    sent(asked("one"))
    assert answers.collect() == 1
    (note,) = notes()
    assert (note["title"], note["body"]) == (title, body)
    assert [h.item_id for h in graph.similar(machine_note)] == [note["id"]], "the nearest of all"
    assert work() == before
    assert before[-1] == [(machine_note, [])]


def test_the_answer_and_the_notes_of_its_session_are_one_witness(desk, monkeypatch):
    """The note of an answer has an address of its own. Two sessions, each with a dialog, were
    four witnesses, and four are enough to retire a note without asking anybody."""
    side = [1.0] + [0.0] * (settings.kb_embed_dim - 1)
    pair = [
        ingest("acme", "note", f"mode {n}", f"use mode {n}", uri=f"session:p{n}", kind="session",
               trust="unverified")
        for n in range(2)
    ]  # fmt: skip
    for n in (1, 2):
        sent(asked(f"one of {n}"), session=f"s{n}")
        ingest("acme", "decision", f"mode 0 in {n}", f"session {n} chose mode 0", kind="session",
               uri=f"session:s{n}", trust="unverified")  # fmt: skip
    assert answers.collect() == 2
    with db.transaction() as conn:  # all lie near the first note, and none near the second
        conn.execute("UPDATE chunks SET embedding = %s::vector WHERE item_id <> %s",
                     (str(side), pair[1]))  # fmt: skip
    monkeypatch.setattr(llm, "evidence_side", lambda *_texts: "a")
    found = evidence.gather_evidence(*pair)
    assert len(found["evidence"]) == 4, "all are asked"
    assert (found["in_favor_a"], found["weighted_a"]) == (2, 2)
    assert found["suggested_resolution"] is None


def test_a_correction_does_not_pass_for_the_words_of_the_owner(desk):
    sent(postgres(), asked("one"))
    assert answers.collect() == 2
    with db.transaction() as conn:
        conn.execute('UPDATE items SET meta = meta || \'{"repo": "acme-api"}\'')
    first, second = (n["id"] for n in notes())
    corrected = supersede(first, new_body="Answer: MariaDB", reason="the session knows better")
    own = frozenset({"acme"})
    caps = scope.ROLE_CAPS["contributor"]
    writer = scope.Principal("ann", read_projects=own, write_projects=own, caps=caps)
    with scope.use_principal(writer):
        proposed, _row = web_write.supersede_for_review(
            second, new_body="Answer: MariaDB, from the web", reason="typo"
        )
    for item_id in (corrected, proposed):
        ((meta,),) = rows("SELECT meta FROM items WHERE id = %s", item_id)
        assert meta == {"repo": "acme-api"}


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
        "5 answers in 5 dialogs of the sessions that arrived in the last 14 days\n"
        "     2  no note: it may hold a secret\n"
        "     1  no note: KB_ANSWER_MACHINES does not name desk\n"
        "     1  no note: it only says yes or go on\n"
        "     1  no note: KB_ANSWER_MACHINES does not name their machine\n"
        "\n"
        "2026-12-22  acme  desk  [no note: KB_ANSWER_MACHINES does not name desk]\n"
        "Question: Which database should acme use?\n"
        "Answer: Postgres\n"
        "(One server, backed up every night)\n"
        "\n"
        "2026-12-22  acme  desk  [no note: it only says yes or go on]\n"
        "Question: Shall I go on?\n"
        "Answer: yes\n"
        "\n"
        "2026-12-22  globex  pipeline (no machine)  "
        "[no note: KB_ANSWER_MACHINES does not name their machine]\n"
    )
    assert "acme  owner  [no note: it may hold a secret]" in text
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
    """The queue holds a text as the rules of its day left it, and a name is never looked at."""
    qid, secret = sent(dialog(("Which one?", "take PLACEHOLDER of the bot"))), "ghp_" + "0" * 36
    with db.transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET content = replace(content, 'PLACEHOLDER', %s), "
            "meta = meta || jsonb_build_object('submitted_by', %s::text) WHERE id = %s",
            (secret, secret, qid),
        )
    text = kb_answers()
    assert "0" * 36 not in text
    assert "[no note: it may hold a secret]" in text


def test_the_command_shows_no_character_that_a_terminal_obeys(kb):
    """Any machine may send a text, and the owner reads it in a terminal."""
    sent(dialog(("Which one?", "\x1b]0;title\x07red\rgreen\tblue\x9b2J\r\nand more")))
    assert "Answer: \ufffd]0;title\ufffdred\ufffdgreen\tblue\ufffd2J\nand more\n" in kb_answers()


def test_the_command_says_what_became_of_each_answer(desk):
    arrived_days_ago(sent(dialog(("Which port?", "port 9090"), call="e")), 20)
    sent(postgres(call="a", at="2026-12-20T09:00:00Z"))
    sent(postgres(call="b"))
    sent(dialog(("Who may deploy?", "only the owner"), call="c"))
    sent(dialog(("Who may read it?", "everybody"), call="d"), by="acme@bench")
    assert answers.collect() == 3
    replaced, latest, deploy = (n["id"] for n in notes())
    sent(dialog(("Which colour?", "a dark green"), call="f"))
    assert [ln[12:] for ln in kb_answers("--days", "30").splitlines() if "[" in ln] == [
        "acme  desk  [no note: it came in too long ago]",
        f"acme  desk  [note {replaced}, superseded by {latest}]",
        f"acme  desk  [note {latest}]",
        f"acme  desk  [note {deploy}]",
        "acme  bench  [no note: KB_ANSWER_MACHINES does not name bench]",
        "acme  desk  [no note yet: kb-worker makes it within ten minutes, or its log says why not]",
    ]
    assert "     2  are notes\n     1  are notes, superseded\n" in kb_answers()


def test_the_numbers_of_the_notes_alone_take_them_out_of_use_again(desk):
    """`kb archive $(kb answers --ids)` is the way back."""
    from kbcli.main import app

    sent(postgres(), dialog(("Who may deploy?", "only the owner"), call="b"))
    sent(postgres(call="c"), project="globex", by="globex@laptop")
    ingest("acme", "decision", "a machine note", "it says: answer of the owner", trust="unverified")
    assert answers.collect() == 3
    first, second, third = (n["id"] for n in notes())
    assert kb_answers("--ids", "--project", "globex") == f"{third}\n"
    listed = kb_answers("--ids")
    assert listed == f"{first}\n{second}\n{third}\n"
    done = CliRunner().invoke(app, ["archive", *listed.split(), "--reason", "a trial"])
    assert done.exit_code == 0 and "3 archived" in done.output
    assert kb_answers("--ids") == ""
    assert answers.collect() == 0, "what was archived does not come back"
    assert f"[note {first}, archived]" in kb_answers()
