"""kbcore.scrub_audit and `kb scrub-audit` — count what is still stored, change nothing.

Rows are written with plain SQL, as they lie there from a time before the rules knew them.
"""

from __future__ import annotations

import pytest
from psycopg.errors import ReadOnlySqlTransaction
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import db, scope, scrub_audit
from kbcore.errors import InvalidOperation

pytestmark = pytest.mark.usefixtures("kb")

SECRET = "hunter42secret"
LOGIN = f'the login is {{"password": "{SECRET}"}} here'
QUOTED = f'{{"quote": "token={SECRET}"}}'
GHO = "gh" + "o_" + "0" * 36
CHUNK = "INSERT INTO chunks (item_id, ord, text, text_hash) VALUES (%s, %s, %s, 'h')"


def _add(sql: str, *params: object) -> int:
    with db.transaction() as conn:
        return conn.execute(sql + " RETURNING id", params).fetchone()[0]


def _item(title: str = "t", body: str = "b", **columns: object) -> int:
    names = ", ".join(columns)
    marks = ", %s" * len(columns)
    return _add(
        f"INSERT INTO items (project, type, title, body{', ' if names else ''}{names}) "  # noqa: S608 — test columns
        f"VALUES ('acme', 'note', %s, %s{marks})",
        title,
        body,
        *columns.values(),
    )


def _queue(content: str, **columns: object) -> int:
    return _add(
        "INSERT INTO ingest_queue (project, kind, content, content_hash, created_at) "
        "VALUES ('acme', 'session', %s, md5(%s), COALESCE(%s::timestamptz, now()))",
        content,
        content,
        columns.get("created_at"),
    )


def _project(name: str, **columns: object) -> None:
    names, marks = ", ".join(["name", *columns]), ", ".join(["%s"] * (1 + len(columns)))
    with db.transaction() as conn:
        conn.execute(
            f"INSERT INTO projects ({names}) VALUES ({marks})",  # noqa: S608 — test columns
            (name, *columns.values()),
        )


def _reports(*args: object, **kw: object) -> dict[str, scrub_audit.StoreReport]:
    return {r.store: r for r in scrub_audit.audit(*args, **kw)}


def test_it_names_store_rule_and_rows_and_reads_every_store():
    _item()
    in_body = _item(body=LOGIN + "\n" + LOGIN)
    in_reason = _item(title="other", supersede_reason=f"was {GHO}")
    in_meta = _item(title="third", meta=QUOTED, tags=[f"token:{SECRET}"])
    for ord_ in (0, 1):
        _add(CHUNK, in_body, ord_, LOGIN)
    source = _add(
        "INSERT INTO sources (kind, uri, project, content_hash) VALUES ('git', %s, 'acme', 'h')",
        f"https://me:{SECRET}@acme.example.com",
    )
    row = _queue(f'{{"say":"DB_PASSWORD={SECRET}\\nMAIL={GHO}"}}')
    mail = _add(
        "INSERT INTO mail_messages (client_id, from_address, from_project, sent_by, to_address, "
        "to_project, seq, subject, body) "
        "VALUES ('c', 'a/b', 'a', 'a@b', 'c/d', 'c', 1, 's', %s)",
        LOGIN,
    )
    channel = _add("INSERT INTO mail_channels (name, purpose) VALUES ('ops', 'p')")
    post = _add(
        "INSERT INTO mail_posts (channel_id, seq, client_id, from_address, sent_by, subject, body) "
        "VALUES (%s, 1, 'c', 'a/b', 'a@b', %s, 'b')",
        channel,
        LOGIN,
    )
    job = _add("INSERT INTO deep_search_jobs (question) VALUES (%s)", LOGIN)
    review = _add(
        "INSERT INTO review_queue (reason, detail) VALUES ('contradiction', %s::jsonb)",
        QUOTED,
    )
    read = _add(
        "INSERT INTO access_log (item_id, tool, query) VALUES (%s, 'cli', %s)", in_body, LOGIN
    )
    miss = _add("INSERT INTO search_misses (query, tool) VALUES (%s, 'cli')", LOGIN)
    _project("acme", guide=LOGIN, guide_at="now")
    _project("globex", description=f"was {GHO}")
    passage = _add(
        "INSERT INTO said_passages (queue_id, project, session_id, said_at, speaker, text) "
        "VALUES (1, 'acme', 's', now(), 'person', %s)",
        LOGIN,
    )
    with db.transaction() as conn:
        for number, asks in (("session:a\x1b[2J", LOGIN), ("session:b", "Which pump?")):
            conn.execute(
                "INSERT INTO session_states (project, session, last_at, asks) "
                "VALUES ('acme', %s, now(), %s)",
                (number, asks),
            )

    found = {name: (r.rows, r.hits, r.ids) for name, r in _reports().items()}
    assert found == {
        "items": (
            4,
            {"credential": 4, "github_token": 1},
            {"credential": [in_body, in_meta], "github_token": [in_reason]},
        ),
        "chunks": (2, {"credential": 2}, {"credential": [in_body]}),
        "sources": (1, {"url_credentials": 1}, {"url_credentials": [source]}),
        "review_queue": (1, {"credential": 1}, {"credential": [review]}),
        "ingest_queue": (
            1,
            {"credential": 1, "github_token": 1},
            {"credential": [row], "github_token": [row]},
        ),
        "mail_messages": (1, {"credential": 1}, {"credential": [mail]}),
        "mail_posts": (1, {"credential": 1}, {"credential": [post]}),
        "deep_search_jobs": (1, {"credential": 1}, {"credential": [job]}),
        "access_log": (1, {"credential": 1}, {"credential": [read]}),
        "search_misses": (1, {"credential": 1}, {"credential": [miss]}),
        # What names a project is its name, so that is what the report gives.
        "projects": (
            2,
            {"credential": 1, "github_token": 1},
            {"credential": ["acme"], "github_token": ["globex"]},
        ),
        "said_passages": (1, {"credential": 1}, {"credential": [passage]}),
        "session_states": (2, {"credential": 1}, {"credential": ["session:a?[2J"]}),
    }
    assert tuple(found) == scrub_audit.STORE_NAMES


def test_a_key_does_not_begin_in_one_column_and_end_in_the_next():
    begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
    _item(title=f"grep {begin}", body=f"or {end}")
    _item(title="other", body=end)
    real = _item(title="third", body=LOGIN)
    assert _reports(stores=["items"])["items"].hits == {"credential": 1}
    assert _reports(stores=["items"])["items"].ids == {"credential": [real]}


def test_the_command_prints_ids_and_never_a_secret():
    ids = [_item(title=f"t{i}", body=LOGIN) for i in range(3)]
    out = CliRunner().invoke(app, ["scrub-audit", "--ids", "2"]).output
    assert f"items: 3 rows read\n  credential: hits 3, ids 3: {ids[0]}, {ids[1]} and 1 more" in out
    assert "ingest_queue: 0 rows read\n" in out and "Nothing was changed." in out
    assert SECRET not in out and "login" not in out, "neither the value nor the text around it"
    one = CliRunner().invoke(app, ["scrub-audit", "--store", "items", "--ids", "0"]).output
    assert f"{ids[0]}, {ids[1]}, {ids[2]}\n" in one and "chunks" not in one
    wrong = CliRunner().invoke(app, ["scrub-audit", "--store", "raw"])
    assert wrong.exit_code == 1 and "unknown store raw" in wrong.output


def test_days_leaves_older_rows_out():
    old = "2026-01-01T00:00:00Z"
    _queue(LOGIN, created_at=old)
    new = _queue(LOGIN + " again")
    old_item = _item(body=LOGIN, created_at=old)
    _add(CHUNK, old_item, 0, LOGIN)
    _project("acme", guide=LOGIN, created_at=old, guide_at="now")
    _project("globex", guide=LOGIN, created_at=old, guide_at=old)
    last_week = _reports(days=7)
    assert last_week["ingest_queue"].ids == {"credential": [new]}
    assert last_week["items"].rows == last_week["chunks"].rows == 0
    assert last_week["projects"].ids == {"credential": ["acme"]}, "an old project, a new guide"
    assert _reports()["chunks"].ids == {"credential": [old_item]}
    assert _reports()["projects"].ids == {"credential": ["acme", "globex"]}
    with pytest.raises(InvalidOperation):
        _reports(days=0)


def test_the_queue_is_read_page_by_page(monkeypatch):
    """The live table holds gigabytes: no more than one page of it may be in memory."""
    ids = [_queue(f"{LOGIN} {i}") for i in range(2 * scrub_audit.QUEUE_PAGE + 1)]
    pages: list[int] = []
    real = scrub_audit._pages
    monkeypatch.setattr(
        scrub_audit, "_pages", lambda *a: (pages.append(len(page)) or page for page in real(*a))
    )
    report = _reports(stores=["ingest_queue"])["ingest_queue"]
    assert report.rows == len(ids) and report.ids == {"credential": ids}
    assert pages == [scrub_audit.QUEUE_PAGE, scrub_audit.QUEUE_PAGE, 1]


def test_it_could_not_write_if_it_tried(monkeypatch):
    iid = _item(body=LOGIN)
    store = scrub_audit.Store(
        "items", "(SELECT nextval('items_id_seq'))::text", "created_at"
    )  # a write hidden in a column
    monkeypatch.setattr(scrub_audit, "STORES", (store,))
    monkeypatch.setattr(scrub_audit, "STORE_NAMES", ("items",))
    with pytest.raises(ReadOnlySqlTransaction):
        _reports()
    with db.connect() as conn:
        assert conn.execute("SELECT body FROM items WHERE id = %s", (iid,)).fetchone() == (LOGIN,)


def test_it_is_for_the_owner_only():
    grantee = scope.Principal(name="g", read_projects=frozenset({"acme"}))
    with scope.use_principal(grantee), pytest.raises(InvalidOperation):
        _reports()
