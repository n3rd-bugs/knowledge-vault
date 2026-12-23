"""A search says when its own filters are why it found nothing (kbcore.item_filters).

A type that does not exist matched nothing, and the bare "no results" read as "the KB knows
nothing": the problem was solved again, or saved twice. Real DB in kb_test via the `kb` fixture.
"""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient
from typer.testing import CliRunner

from kbcore import embed, principals, scope
from kbcore.config import settings
from kbcore.errors import EmbedderUnavailable, InvalidOperation
from kbcore.ingest import ingest
from kbcore.models import ITEM_TYPES
from kbcore.search import search
from kbcore.search_text_only import NOTE
from kbmcp.server import kb_search

TEST_TOKEN = "kbtest-" + "0" * 32
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture(autouse=True)
def item(kb) -> None:
    ingest("acme", "bug", "Relay stuck", "The relay never opens.", tags=["protocol:spi"])
    assert "Relay stuck" in kb_search("relay"), "the premise: without a filter it is found"


def test_an_unknown_type_is_refused_with_the_valid_ones(monkeypatch):
    refusal = f"unknown type 'bugfix'; one of {', '.join(ITEM_TYPES)}"
    with pytest.raises(InvalidOperation) as err:
        search("relay", type="bugfix")
    assert str(err.value) == refusal
    with pytest.raises(ToolError, match="unknown type 'bugfix'; one of note, decision"):
        kb_search("relay", type="bugfix")

    from kbcli.main import app
    from kbrest.server import build_app

    cli = CliRunner().invoke(app, ["search", "relay", "--type", "bugfix"])
    assert cli.exit_code == 1 and refusal in cli.output
    monkeypatch.setattr(settings, "kb_token", TEST_TOKEN)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    params = {"q": "relay", "type": "bugfix"}
    answer = TestClient(build_app()).get("/api/search", params=params, headers=AUTH)
    assert (answer.status_code, answer.json()) == (400, {"error": refusal})


def test_an_empty_search_names_the_filters_it_had():
    assert (
        kb_search("relay", type="note", project="acme")
        == "no match with type=note, project=acme; try without them"
    )
    assert kb_search("relay", tags=["SPI"]) == "no match with tags=SPI; try without it"
    assert (
        kb_search("relay", domain="web", tags=["protocol:spi", "hw:x"], as_of="2020-01-01")
        == "no match with domain=web, tags=protocol:spi,hw:x, as_of=2020-01-01; try without them"
    )
    assert "Relay stuck" in kb_search("relay", type="bug", project="acme"), "hits are unchanged"

    from kbcli.main import app

    cli = CliRunner().invoke(app, ["search", "relay", "-t", "note", "-p", "acme"])
    assert cli.stdout == "no match with type=note, project=acme; try without them\n"


def test_without_a_filter_an_empty_search_blames_none():
    """Boosting a project is no filter, and here the caller may read nothing at all."""
    principals.create_principal("empty", kind="token", role="reader")
    with scope.use_principal(principals.resolve_name("empty")):
        assert kb_search("relay", boost_project="acme") == "no results"


def test_a_hidden_project_and_a_missing_one_get_the_same_answer():
    ingest("globex", "note", "Relay contract", "Not for everyone.")
    principals.create_principal("acme-reader", kind="token", role="reader")
    principals.grant("acme-reader", "acme", rw=False)
    with scope.use_principal(principals.resolve_name("acme-reader")):
        hidden = kb_search("relay", project="globex")
        missing = kb_search("relay", project="initech")
    assert hidden == "no match with project=globex; try without it"
    assert missing == hidden.replace("globex", "initech")


def test_a_search_without_the_embedder_says_both(monkeypatch):
    def down(texts, **kw):
        raise EmbedderUnavailable("embedding call failed")

    monkeypatch.setattr(embed, "embed_texts", down)
    assert kb_search("relay", type="note").splitlines() == [
        NOTE,
        "",
        "no match with type=note; try without it",
    ]
