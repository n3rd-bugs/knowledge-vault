"""items.archive_item — owner one-off archive (Invariant 5 status flip).

A reversible flip active→archived, never a delete; idempotent on non-active
items; audit stamp in meta; NotFound on a missing id. This is the primitive
behind `kb archive`, for retiring test fixtures / vendor-scan noise that the
date-based nightly archive_stale never reaches.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import db, items, review, scope
from kbcore.consolidation import archive_stale
from kbcore.errors import KBError, NotFound
from kbcore.ingest import ingest
from kbcore.supersede import supersede

pytestmark = pytest.mark.usefixtures("kb")


def _status(item_id: int) -> str:
    with db.connect() as conn:
        return conn.execute("SELECT status FROM items WHERE id = %s", (item_id,)).fetchone()[0]


def test_archive_flips_active_to_archived_with_audit():
    iid = ingest("proj-x", "note", "throwaway", "test fixture body", kind="chat", uri="arc:1")
    assert items.archive_item(iid, reason="tier-1 test fixture") is True
    assert _status(iid) == "archived"
    detail = items.get_item(iid)
    assert detail.meta["archived"]["reason"] == "tier-1 test fixture"
    assert detail.meta["archived"]["at"]  # ISO timestamp recorded
    # body preserved — a flip, not a delete
    assert detail.body == "test fixture body"


def test_archive_is_idempotent_on_non_active():
    iid = ingest("proj-x", "note", "t", "b", kind="chat", uri="arc:2")
    assert items.archive_item(iid, reason="first") is True
    assert items.archive_item(iid, reason="second") is False  # already archived → no churn
    detail = items.get_item(iid)
    assert detail.meta["archived"]["reason"] == "first", "the first audit stamp is not overwritten"


def test_a_secret_in_the_reason_is_not_stored():
    """A note is archived for exactly that: "it held the token …"."""
    token = "gh" + "p_" + "0" * 36
    held, plain = (
        ingest("proj-x", "note", f"t{i}", "b", kind="chat", uri=f"arc:s{i}") for i in range(2)
    )
    assert items.archive_item(held, reason=f"it held the token {token}") is True
    assert items.archive_item(plain) is True
    with db.connect() as conn:  # the stored text: kb_get hides a secret anyway
        stored = conn.execute(
            "SELECT meta #>> '{archived,reason}' FROM items WHERE id = ANY(%s) ORDER BY id",
            ([held, plain],),
        ).fetchall()
    assert stored == [("it held the token [REDACTED:github_token]",), (None,)]


def test_an_archived_note_comes_back():
    """Archived by hand, by the night because nobody read it, or rejected: search finds it again."""
    by_hand, unread = (
        ingest("proj-x", "note", f"valve {n}", f"the valve {n}", kind="chat", uri=f"arc:b{n}")
        for n in range(2)
    )
    turned_down = ingest("proj-x", "note", "valve 2", "the valve 2", trust="unverified", uri="b2")
    row = review.queue_review(turned_down, "unverified_extraction", {"rejected_count": 0})
    items.archive_item(by_hand, reason="wrong list")
    review.reject(row)
    assert archive_stale(datetime.now(UTC) + timedelta(days=1)) == 1
    everything = [by_hand, unread, turned_down]
    assert {_status(i) for i in everything} == {"archived"}

    asked = CliRunner().invoke(app, ["archive", "--undo", *map(str, everything), "999999"])

    assert asked.exit_code == 0, asked.output
    assert "3 of 4 brought back" in asked.output and "999999 does not exist" in asked.output
    assert {_status(i) for i in everything} == {"active"}
    meta = items.get_item(by_hand).meta
    assert meta["unarchived"]["was"]["reason"] == "wrong list" and "archived" not in meta
    assert items.unarchive_item(by_hand) is False, "it is not archived any more"


def test_what_was_replaced_does_not_come_back_as_an_archived_note():
    old = ingest("proj-x", "note", "old", "8 MHz", kind="chat", uri="arc:o")
    new = ingest("proj-x", "note", "new", "10 MHz", kind="chat", uri="arc:n")
    supersede(old, new_item_id=new, reason="measured again")
    assert items.unarchive_item(old) is False and _status(old) == "superseded"


def test_only_the_owner_brings_a_note_back():
    iid = ingest("proj-x", "note", "t", "b", kind="chat", uri="arc:g")
    items.archive_item(iid)
    mine = frozenset({"proj-x"})
    guest = scope.Principal("acme@host-b", kind="token", read_projects=mine, write_projects=mine)
    with scope.use_principal(guest), pytest.raises(KBError):
        items.unarchive_item(iid)
    assert _status(iid) == "archived"


def test_the_command_asks_why():
    iid = ingest("proj-x", "note", "t", "b", kind="chat", uri="arc:w")
    asked = CliRunner().invoke(app, ["archive", str(iid)])
    assert asked.exit_code == 1 and "--reason" in asked.output and _status(iid) == "active"


def test_archive_missing_id_raises_notfound():
    with pytest.raises(NotFound):
        items.archive_item(999999, reason="nope")


def test_archived_item_leaves_default_search():
    from kbcore.search import search

    iid = ingest(
        "proj-x", "gotcha", "zzarchivetoken gotcha", "body zzarchivetoken", kind="chat", uri="arc:3"
    )
    assert any(h.item_id == iid for h in search("zzarchivetoken")), "active item is searchable"
    items.archive_item(iid, reason="cleanup")
    assert not any(h.item_id == iid for h in search("zzarchivetoken")), (
        "archived item drops from default search"
    )
