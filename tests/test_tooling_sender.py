"""Whose text may place an item in ``kb-system`` (kbcore.project_router.may_place).

A submission may not name the reserved project, but the nightly drain runs as the owner and
moved every extracted item there that mentions a KB path. So a stolen token for any project
could put a harmful "fix" where the sessions that maintain this server look first. The drain
asks who sent the text now. Real DB (kb_test); the extractor is a stub.
"""

from __future__ import annotations

import json

import pytest

from kbcore import db, documents, ingest_queue, llm, principals, reprocess, scope
from kbcore.config import settings
from kbcore.errors import InvalidOperation
from kbcore.extract_hygiene import evaluate
from kbcore.items import get_item
from kbcore.project_router import may_place
from kbworker import consolidate, sessions

pytestmark = pytest.mark.usefixtures("kb")

FACT = "The queue lives in src/kbcore/no_such_queue.py and must be emptied by hand."
ITEM = {
    "type": "gotcha",
    "title": "empty the queue by hand",
    "body": FACT,
    "quote": "must be emptied by hand",
    "tags": [],
}


def _machine(name: str, *projects: str) -> scope.Principal:
    return scope.Principal(
        name=name,
        kind="token",
        read_projects=frozenset(projects),
        write_projects=frozenset(projects),
        caps=scope.ROLE_CAPS["contributor"],
    )


@pytest.fixture(autouse=True)
def _stub_extractor(monkeypatch):
    monkeypatch.setattr(llm, "extract_items", lambda _text: [dict(ITEM)])


def _groups(monkeypatch, value: str) -> None:
    monkeypatch.setattr(settings, "kb_project_groups", value)


def _drained():
    """What the nightly drain makes of the queued text: the one item it stores."""
    assert consolidate._drain_ingest_queue() == (1, 1)
    with db.connect() as conn:
        rows = conn.execute("SELECT id FROM items ORDER BY id DESC LIMIT 1").fetchall()
    return get_item(rows[0][0])


# --- the drain ------------------------------------------------------------------------


def test_a_machine_token_cannot_place_an_item_in_kb_system(tmp_path, monkeypatch):
    (tmp_path / "acme").mkdir()  # acme's own tree is known here, and has no such file
    monkeypatch.setattr(settings, "kb_git_repos", str(tmp_path / "acme"))
    with scope.use_principal(_machine("acme@laptop", "acme")):
        assert ingest_queue.enqueue("acme", FACT, kind="memory").id is not None
    item = _drained()
    assert item.project == "acme" and item.trust == "unverified"
    assert item.meta["kb_tooling"] is True and item.meta["submitted_by"] == "acme@laptop"
    assert "rerouted_from" not in item.meta
    assert "unresolved_refs" not in item.meta, "a KB file is not missed in acme's tree"


def test_the_owners_own_session_still_files_it_there():
    assert ingest_queue.enqueue("acme", FACT, kind="memory").id is not None
    item = _drained()
    assert (item.project, item.meta["rerouted_from"]) == ("kb-system", "acme")
    assert "kb_tooling" not in item.meta


def test_a_machine_of_a_project_in_the_same_group_may(monkeypatch):
    _groups(monkeypatch, "kb=kb-system,vault-dev;clients=acme,acme-web")
    with scope.use_principal(_machine("vault-dev@laptop", "vault-dev")):
        ingest_queue.enqueue("vault-dev", FACT, kind="memory")
    item = _drained()
    assert (item.project, item.meta["rerouted_from"]) == ("kb-system", "vault-dev")


@pytest.mark.parametrize(
    ("senders", "place", "stamp"),
    [
        (["owner", "owner"], "kb-system", "owner"),
        (["owner", "acme@laptop"], "acme", None),
        (["acme@laptop", "owner"], "acme", None),
        (["owner", None], "acme", None),  # queued before the stamp existed
        (["acme@laptop", "acme@laptop"], "acme", "acme@laptop"),
    ],
)
def test_a_session_joined_from_several_senders_has_none(monkeypatch, senders, place, stamp):
    """The drain reads all rows under one session address as one text. Whoever may read an item
    of an owner's session knows its address, so the first row's sender proves nothing about the
    rows after it."""
    for n, sender in enumerate(senders):
        who = _machine(sender, "acme") if sender and sender != "owner" else scope.OWNER
        with scope.use_principal(who):
            text = f"user: {FACT if n else 'the build is green again'}\n"
            row = ingest_queue.enqueue("acme", text, source_uri="session:0b1c")
        with db.transaction() as conn:  # quiet for an hour: the rows are read together
            conn.execute("UPDATE ingest_queue SET created_at = now() - interval '1 hour'")
            if sender is None:
                conn.execute(
                    "UPDATE ingest_queue SET meta = meta - 'submitted_by' WHERE id = %s", (row.id,)
                )
    assert consolidate._drain_ingest_queue() == (2, 1)
    with db.connect() as conn:
        project, meta = conn.execute("SELECT project, meta FROM items").fetchone()
    assert (project, meta.get("submitted_by")) == (place, stamp)
    assert meta.get("kb_tooling", False) is (place == "acme")


# --- who counts -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sender", "trusted"),
    [
        ("owner", True),
        ("vault-dev@laptop", True),
        ("kb-system@laptop", True),
        ("acme@laptop", False),  # a group, but another one
        ("globex@vault-dev", False),  # the machine's name is not the project
        ("vault-dev", False),  # a person of that name, no machine token
        ("owner@laptop", False),
        ("google:kb-system", False),
        ("", False),
        (None, False),  # queued before the stamp existed
    ],
)
def test_the_owner_and_the_group_of_kb_system_are_trusted(monkeypatch, sender, trusted):
    _groups(monkeypatch, "kb=kb-system,vault-dev;clients=acme,acme-web")
    assert may_place(sender) is trusted


@pytest.mark.parametrize("name", ["owner", " Owner "])
def test_nobody_else_can_be_called_owner(name):
    """The stamp is a name, and this one opens ``kb-system``."""
    with pytest.raises(InvalidOperation, match="it would read as the KB owner"):
        principals.create_principal(name, kind="google", email="someone@example.com")


def test_a_malformed_group_list_trusts_the_owner_only(monkeypatch, caplog):
    _groups(monkeypatch, "kb=kb-system")
    assert may_place("owner") is True and may_place("kb-system@laptop") is False
    assert "KB_PROJECT_GROUPS is malformed" in caplog.text


def test_only_items_about_the_kb_are_marked():
    plain = evaluate(project="acme", title="port", body="It listens on 9090.", sender="acme@l")
    assert plain.project == "acme" and plain.meta() == {}
    filed = evaluate(project="kb-system", title="t", body=FACT, sender="kb-system@l")
    assert filed.project == "kb-system" and "kb_tooling" not in filed.meta()


# --- the paths that skip the queue -----------------------------------------------------------


def test_a_local_run_is_the_owners(tmp_path):
    """``kb ingest-session`` extracts at once, and the owner is who runs it."""
    transcript = tmp_path / "s.jsonl"
    line = {"type": "user", "message": {"role": "user", "content": FACT}}
    transcript.write_text(json.dumps(line) + "\n", encoding="utf-8")
    assert sessions.ingest_session(transcript, "acme").saved == 1
    with db.connect() as conn:
        project, meta = conn.execute("SELECT project, meta FROM items").fetchone()
    assert project == "kb-system" and meta["submitted_by"] == "owner"


@pytest.mark.parametrize(
    ("senders", "place"),
    [(["owner"], "kb-system"), (["acme@l"], "acme"), (["owner", "acme@l"], "acme"), ([], "acme")],
)
def test_a_replay_belongs_to_whoever_sent_the_text(monkeypatch, senders, place):
    """``kb reprocess`` runs as the owner over text that others sent. Two senders under one
    session address prove nothing about either."""
    plain = {**ITEM, "body": "The pump trips at 30 V.", "quote": "trips at 30 V"}
    text = f"The pump trips at 30 V. {FACT}"
    for n, sender in enumerate(senders or [None]):
        monkeypatch.setattr(llm, "extract_items", lambda _t, n=n: [{**plain, "title": f"v {n}"}])
        meta = {"submitted_by": sender} if sender else None
        sessions.extract_and_ingest(text, "acme", "session:0b1c", extra_meta=meta)
    monkeypatch.setattr(llm, "extract_items", lambda _t: [dict(ITEM)])
    (source, *_rest) = reprocess.reprocessable_sources()
    assert reprocess.reprocess_source(source["source_id"], shadow=False)["saved"] == 1
    with db.connect() as conn:
        project, meta = conn.execute(
            "SELECT project, meta FROM items WHERE title = %s", (ITEM["title"],)
        ).fetchone()
    assert project == place and meta.get("kb_tooling", False) is (place == "acme")


@pytest.mark.parametrize(("second", "place"), [(None, "kb-system"), ("acme@laptop", "acme")])
def test_a_document_is_replayed_for_whoever_stored_it(monkeypatch, second, place):
    """Its card names the sender as well. A token may store its own text under the name of a
    document that the owner sent, and the replay of that text is not the owner's."""
    plain = {**ITEM, "title": "the pump", "body": "It trips at 30 V.", "quote": "trips at 30 V"}
    monkeypatch.setattr(llm, "extract_items", lambda _t: [plain])
    text = f"The pump trips at 30 V. {FACT}"
    doc = documents.put_document("acme", "notes.md", content=text.encode(), extract=True)
    assert consolidate._drain_ingest_queue() == (1, 1)
    if second:
        with scope.use_principal(_machine(second, "acme")):
            doc = documents.put_document("acme", "notes.md", content=FACT.encode())
    monkeypatch.setattr(llm, "extract_items", lambda _t: [dict(ITEM)])
    assert reprocess.reprocess_source(doc.source_id, shadow=False)["saved"] == 1
    with db.connect() as conn:
        (project,) = conn.execute(
            "SELECT project FROM items WHERE title = %s", (ITEM["title"],)
        ).fetchone()
    assert project == place
