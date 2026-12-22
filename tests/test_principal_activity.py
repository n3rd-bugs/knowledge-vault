"""Activity is an owner-only, all-history view of the three signals."""

import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import principal_activity, principals, scope
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation
from kbcore.ingest import ingest


def test_activity_sources_and_dormant_list(kb):
    with scope.use_principal(scope.OWNER):
        for name in ("acme@old", "acme@never", "acme@recent", "acme@dead", "ordinary"):
            principals.create_principal(name)
        principals.revoke("acme@dead")
        item = ingest("acme", "note", "example", "example body", uri="example")
        with transaction() as conn:
            conn.execute(
                "INSERT INTO access_log (item_id, tool, principal, ts) "
                "VALUES (%s, 'test', %s, now() - interval '150 days')",
                (item, "acme@old"),
            )
            conn.execute(
                "INSERT INTO ingest_queue (project, kind, content, content_hash, meta, created_at) "
                "VALUES ('acme', 'session', 'example', 'fake-hash', "
                "jsonb_build_object('submitted_by', %s::text), now() - interval '120 days')",
                ("acme@old",),
            )
            conn.execute(
                "INSERT INTO mail_boxes (address, project, machine, last_seen_at) "
                "VALUES ('acme/old', 'acme', 'old', now() - interval '90 days'), "
                "('acme/recent', 'acme', 'recent', now())"
            )
        with connect() as conn:
            seen = principal_activity.last_seen(conn)
            age = conn.execute("SELECT now() - %s", (seen["acme@old"],)).fetchone()[0]
        assert 89 < age.total_seconds() / 86400 < 91
        assert seen["acme@never"] is None and "acme@dead" not in seen
        assert [row.name for row in principal_activity.dormant()] == ["acme@never", "acme@old"]
        assert [row.name for row in principal_activity.dormant(100)] == ["acme@never"]
        result = CliRunner().invoke(app, ["principal", "dormant"])
        assert result.exit_code == 0, result.output
        assert "acme@never" in result.output and "never used" in result.output
        assert "acme@recent" not in result.output and "ordinary" not in result.output
        with pytest.raises(ValueError):
            principal_activity.dormant(-1)
        with scope.use_principal(principals.resolve_name("ordinary")):
            with pytest.raises(InvalidOperation):
                principal_activity.dormant()
