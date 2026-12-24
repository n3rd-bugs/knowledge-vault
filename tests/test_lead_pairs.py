"""The two nightly scans for near pairs (kbcore.lead_pairs) against the comparison they replace.

Until 2026-12 a join in Postgres compared every note with every other one. That query is kept
here, as the reference: numpy may only save its time, never change its answer.
"""

from __future__ import annotations

import json
import random
import subprocess
import sys

import pytest

from kbcore import consolidation, db, lead_pairs
from kbcore.config import settings

pytestmark = pytest.mark.usefixtures("kb")

PROJECT = "near"

REFERENCE = """
SELECT ia.id, ib.id, 1 - (ca.embedding <=> cb.embedding) AS sim
FROM items ia
JOIN chunks ca ON ca.item_id = ia.id AND ca.ord = 0
JOIN items ib ON ib.project = ia.project AND ib.id > ia.id AND ib.status = 'active'
JOIN chunks cb ON cb.item_id = ib.id AND cb.ord = 0
WHERE ia.project = %(project)s AND ia.status = 'active'
  AND ia.type NOT IN ('summary', 'report') AND ib.type NOT IN ('summary', 'report')
  AND ca.embedding IS NOT NULL AND cb.embedding IS NOT NULL
  AND ca.embed_model = %(model)s AND cb.embed_model = %(model)s
  AND (1 - (ca.embedding <=> cb.embedding)) >= %(low)s
  AND (1 - (ca.embedding <=> cb.embedding)) < %(high)s
  {unjudged}
ORDER BY sim DESC, ia.id, ib.id
LIMIT %(limit)s
"""
UNJUDGED = """AND NOT EXISTS (SELECT 1 FROM contradiction_judgements cj
  WHERE cj.a_id = ia.id AND cj.b_id = ib.id AND cj.embed_model = %(model)s)"""


def _reference(low, high, *, skip_judged=False, limit=None, project=PROJECT):
    sql = REFERENCE.format(unjudged=UNJUDGED if skip_judged else "")
    params = {"project": project, "model": settings.kb_embed_model, "low": low, "high": high}
    with db.connect() as conn:
        return [tuple(r) for r in conn.execute(sql, params | {"limit": limit}).fetchall()]


def _add(conn, vector, *, project=PROJECT, type_="note", status="active", model=None, ord_=0):
    """One item with one chunk; ``ord_`` 1 adds a second chunk behind an empty-handed first."""
    n = conn.execute("SELECT count(*) FROM items").fetchone()[0]
    item_id = conn.execute(
        "INSERT INTO items (project, type, title, body, status) VALUES (%s, %s, %s, %s, %s) "
        "RETURNING id",
        (project, type_, f"note {n}", f"body {n}", status),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO chunks (item_id, ord, text, text_hash, embedding, embed_model) "
        "VALUES (%s, %s, %s, %s, %s::vector, %s)",
        (
            item_id,
            ord_,
            f"text {n}",
            f"hash {n}",
            None if vector is None else json.dumps(vector),
            model or settings.kb_embed_model,
        ),
    )
    return item_id


def _near(centre, spread, rng):
    return [x + rng.gauss(0, spread) for x in centre]


@pytest.fixture()
def notes():
    """Ten groups of notes, more or less close together, and everything that a scan leaves out."""
    rng = random.Random(20261223)
    dim = settings.kb_embed_dim
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO projects (name, domain) VALUES (%s, 'web'), ('other', 'web')", (PROJECT,)
        )
        ids = []
        for group in range(10):
            centre = [rng.gauss(0, 1) for _ in range(dim)]
            for _ in range(9):
                # lengths differ on purpose: the cosine must not care
                size = rng.uniform(0.2, 5)
                vector = [size * x for x in _near(centre, 0.05 + 0.07 * group, rng)]
                ids.append(_add(conn, vector))
        twin = [rng.gauss(0, 1) for _ in range(dim)]
        ids += [_add(conn, twin), _add(conn, twin)]  # the same vector twice: cosine 1
        for other in (
            {"type_": "summary"},
            {"type_": "report"},
            {"status": "archived"},
            {"status": "superseded"},
            {"status": "duplicate"},
            {"model": "another-model"},
            {"project": "other"},
            {"ord_": 1},
        ):
            _add(conn, twin, **other)
        _add(conn, None)
        _add(conn, [0.0] * dim)
    return ids


CASES = [(0.97, 2.0), (0.80, 0.95), (0.60, 0.9), (0.9999, 2.0), (1.5, 2.0)]


@pytest.mark.parametrize("small", [False, True], ids=["in one piece", "in many pieces"])
def test_same_pairs_as_the_join(notes, monkeypatch, small):
    if small:  # the seams: a pair whose two notes are in different blocks, a list cut in the middle
        monkeypatch.setattr(lead_pairs, "ROWS_AT_ONCE", 7)
        monkeypatch.setattr(lead_pairs, "PAIRS_AT_ONCE", 5)
    sizes = []
    for low, high in CASES:
        expected = _reference(low, high)
        assert lead_pairs.lead_pairs(PROJECT, low, high) == expected
        sizes.append(len(expected))
        for limit in (0, 1, 13):
            assert lead_pairs.lead_pairs(PROJECT, low, high, limit=limit) == expected[:limit]
    assert sizes[0] > 30 and sizes[1] > 30 and sizes[3] == 1 and sizes[4] == 0, sizes


def test_a_pair_exactly_on_the_limit_counts(notes):
    """The proposal is rounded, the limit is not: Postgres' own value decides on both sides."""
    for a, b, sim in _reference(0.5, 2.0)[5:60:5]:
        assert (a, b, sim) in lead_pairs.lead_pairs(PROJECT, sim, 2.0)
        assert (a, b, sim) not in lead_pairs.lead_pairs(PROJECT, 0.5, sim)


def test_judged_pairs_are_left_out_and_make_room(notes):
    offered = consolidation.contradiction_pairs(PROJECT)
    assert offered == _reference(0.80, 0.95, skip_judged=True)
    for a, b, _ in offered[:10]:
        consolidation.record_pair_judgement(a, b, False)
    assert consolidation.contradiction_pairs(PROJECT) == offered[10:]
    assert consolidation.contradiction_pairs(PROJECT, limit=4) == offered[10:14]


def test_a_new_embedder_opens_judged_pairs_again(notes, monkeypatch):
    a, b, _ = consolidation.contradiction_pairs(PROJECT)[0]
    consolidation.record_pair_judgement(a, b, False)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE chunks SET embed_model = 'next-model' WHERE item_id = ANY(%s)", (notes,)
        )
    monkeypatch.setattr(settings, "kb_embed_model", "next-model")
    assert (a, b) in {(x, y) for x, y, _ in consolidation.contradiction_pairs(PROJECT)}


def test_an_item_that_retires_during_the_scan_is_not_offered(notes, monkeypatch):
    """Postgres decides at the end, so what happened since the vectors were read counts."""
    a, _, _ = consolidation.duplicate_pairs(PROJECT, 0.97)[0]
    propose = lead_pairs._propose

    def retire_meanwhile(rows, low):
        with db.transaction() as conn:
            conn.execute("UPDATE items SET status = 'archived' WHERE id = %s", (a,))
        return propose(rows, low)

    monkeypatch.setattr(lead_pairs, "_propose", retire_meanwhile)
    assert a not in {x for pair in consolidation.duplicate_pairs(PROJECT, 0.97) for x in pair[:2]}


def test_what_the_owner_said_is_in_no_pair(notes):
    """No verdict of a model may fold or retire the owner's words (kbcore.answers). All other
    pairs stay as they are, in their order."""
    own = notes[3]
    everything = _reference(0.5, 2.0)
    with db.transaction() as conn:
        conn.execute(
            'UPDATE items SET meta = meta || \'{"said_by": "owner"}\' WHERE id = %s', (own,)
        )
    others = [pair for pair in everything if own not in pair[:2]]
    assert len(everything) - len(others) > 3
    assert lead_pairs.lead_pairs(PROJECT, 0.5, 2.0) == others


@pytest.mark.parametrize("project", ["empty", "single"])
def test_a_project_without_two_notes_has_no_pairs(project):
    with db.transaction() as conn:
        conn.execute("INSERT INTO projects (name, domain) VALUES (%s, 'web')", (project,))
        if project == "single":
            _add(conn, [1.0] * settings.kb_embed_dim, project=project)
    assert consolidation.duplicate_pairs(project, 0.97) == []
    assert consolidation.contradiction_pairs(project, limit=5) == []


def test_numpy_is_loaded_by_a_scan_only():
    """`kb` starts at every prompt on the server itself; numpy would cost each start 0.1 s."""
    code = (
        "import sys, kbcli.main, kbworker.consolidate, kbmcp.server;"
        "sys.exit('numpy is loaded' if 'numpy' in sys.modules else 0)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-600:]
