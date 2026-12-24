"""What the nightly models make of a project's guide (PLAN.md §7.2, kbcore.guide_prompt).

It is in every request about a text of its project, in no other request and in no text. So a
guide can explain a word and steer the choice, but nothing can be quoted from it, and a changed
guide has nothing read again. Without one each request is what it always was.

Only the model server is a stand-in: everything between the queue and the request is real.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import (
    db,
    guide_prompt,
    ingest_queue,
    items,
    llm,
    llm_verify,
    project_guide,
    quote_rules,
    reprocess,
)
from kbcore.chunk import count_tokens
from kbcore.config import settings
from kbworker import cohort, consolidate, ensemble, prep
from kbworker.windows import TOKENIZER_SAFETY, _fit_windows

pytestmark = pytest.mark.usefixtures("kb")

GUIDE = "acme steers the pumps of a waterworks.\nHBRG = the half-bridge board, revision C."
READER_WITH_GUIDE = llm.SYSTEM_PROMPT + guide_prompt._FOR_READER + GUIDE
JUDGE_WITH_GUIDE = llm_verify._VERIFY_SYSTEM + guide_prompt._FOR_JUDGE + GUIDE
READER, JUDGE = llm.SYSTEM_PROMPT, llm_verify._VERIFY_SYSTEM

#: What was said in one session of each project; every reader takes a sentence of its own.
SAID = {
    "acme": (
        "The pump stalled below 4 bar because the HBRG limits the current to 9 A.",
        "We set HBRG_ILIM to 12 A, and the pump started at 2 bar in all ten runs.",
    ),
    "globex": (
        "The importer skips a row without a customer number since version 3.",
        "We set IMPORT_STRICT to 1, and the importer stopped at the first bad row.",
    ),
}
PRIMARY, SECOND = "prime", "second"


def _transcript(*said: str) -> str:
    rows = [{"type": "user", "message": {"content": "What did we find out today?"}}]
    rows += [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
        for text in said
    ]
    return "".join(json.dumps(row) + "\n" for row in rows)


def _note(quote: str) -> dict:
    return {
        "type": "gotcha",
        "title": quote.split(",")[0][:60],
        "body": f"Found in a session: {quote}",
        "quote": quote,
        "tags": [],
    }


def _reads(model: str, text: str) -> str:
    """The first reader finds the first sentence, the second one the second."""
    nth = 0 if model == PRIMARY else 1
    return json.dumps({"items": [_note(said[nth]) for said in SAID.values() if said[nth] in text]})


class Server:
    """Ollama's /api/chat. It keeps each request; ``reads`` and ``judges`` make the replies."""

    def __init__(self) -> None:
        self.asked: list[dict] = []
        self.reads: Callable[[str, str], str] = _reads
        self.judges = '{"supported": true, "reason": "it is there"}'

    def post(self, url: str, *, json: dict, timeout: object = None) -> httpx.Response:
        assert url.endswith("/api/chat"), url
        self.asked.append(json)
        system, user = (message["content"] for message in json["messages"])
        if system.startswith(READER):
            content = self.reads(json["model"], user)
        else:
            assert system.startswith((JUDGE, *llm_verify.QUICK_CHECKS.values())), system
            content = self.judges
        reply = {"message": {"content": content}}
        return httpx.Response(200, json=reply, request=httpx.Request("POST", url))

    def systems(self, project: str) -> dict[str, set[str]]:
        """The instructions of all requests about ``project``'s text, by reader and judge."""
        found: dict[str, set[str]] = {"reader": set(), "judge": set()}
        for request in self.asked:
            system, user = (message["content"] for message in request["messages"])
            assert GUIDE not in user and "waterworks" not in user, "the guide is in the text"
            if any(said in user for said in SAID[project]):
                found["reader" if system.startswith(READER) else "judge"].add(system)
        return found


@pytest.fixture()
def server(monkeypatch) -> Server:
    server = Server()
    monkeypatch.setattr(httpx, "post", server.post)
    return server


@pytest.fixture(autouse=True)
def _night(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "kb_raw", tmp_path / "raw")
    monkeypatch.setattr(settings, "kb_extract_model", PRIMARY)
    monkeypatch.setattr(settings, "kb_ensemble_secondary_judge", SECOND)
    # Neither the hour nor the mains may end these nights, and two of them fit into one day.
    monkeypatch.setattr(settings, "kb_drain_deadline", "")
    monkeypatch.setattr(settings, "kb_drain_deadline_days", "")
    monkeypatch.setattr(settings, "kb_power_db", "")
    monkeypatch.setattr(
        ingest_queue, "drain_day_start", lambda: datetime.now(UTC) + timedelta(days=1)
    )
    consolidate.reset_stop_cache()
    ensemble.reset_shadow_counter()
    yield
    consolidate.reset_stop_cache()


#: One reader; two readers and their judges; two readers whose notes are only counted.
MODES = {"one": ("", True), "live": (SECOND, False), "shadow": (SECOND, True)}


@pytest.fixture(params=sorted(MODES))
def mode(request, monkeypatch) -> str:
    _use(monkeypatch, request.param)
    return request.param


def _use(monkeypatch, mode: str) -> None:
    extras, shadow = MODES[mode]
    monkeypatch.setattr(settings, "kb_extract_ensemble", extras)
    monkeypatch.setattr(settings, "kb_ensemble_shadow", shadow)


def _enqueue(project: str, *said: str) -> int:
    queued = ingest_queue.enqueue(project, _transcript(*(said or SAID[project])), kind="session")
    assert queued.id is not None
    return queued.id


def _row(queue_id: int) -> tuple:
    with db.connect() as conn:
        return conn.execute(
            "SELECT status, saved_count, rejected_count FROM ingest_queue WHERE id = %s",
            (queue_id,),
        ).fetchone()


def _metas(project: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute("SELECT meta FROM items WHERE project = %s", (project,)).fetchall()
    return [meta for (meta,) in rows]


# --- where it stands ------------------------------------------------------------------------


def test_every_request_about_a_project_has_its_guide_and_no_other_has_it(server, mode):
    """Both sessions are read in one cohort, where each text must keep its own guide."""
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)
    rows = [_enqueue(project) for project in ("globex", "acme")]
    consolidate._drain_ingest_queue()
    assert [_row(row)[0] for row in rows] == ["extracted", "extracted"]
    judges = mode != "one"
    assert server.systems("acme") == {
        "reader": {READER_WITH_GUIDE},
        "judge": {JUDGE_WITH_GUIDE} if judges else set(),
    }
    assert server.systems("globex") == {
        "reader": {READER},
        "judge": {JUDGE} if judges else set(),
    }


@pytest.mark.parametrize("project", ["acme", "globex"])
def test_the_short_questions_have_it_too(server, monkeypatch, project):
    """What only the second reader found is judged by short questions (``KB_JUDGE_QUICK``)."""
    _use(monkeypatch, "live")
    monkeypatch.setattr(settings, "kb_judge_quick", "differs,facts")
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)
    _enqueue(project)
    consolidate._drain_ingest_queue()
    behind = guide_prompt._FOR_JUDGE + GUIDE if project == "acme" else ""
    asked = {text + behind for text in (JUDGE, *llm_verify.QUICK_CHECKS.values())}
    assert server.systems(project)["judge"] == asked


def test_without_a_guide_nothing_changes(server, mode, monkeypatch):
    """One text in three projects gives the same requests, to the byte: with the switch off, with
    no guide, and after one was taken away. What is stored says nothing about guides."""
    asked = {}
    for project in ("switched-off", "without", "taken-away"):
        monkeypatch.setattr(settings, "kb_project_guides", project != "switched-off")
        items.set_project(project)
        if project != "without":
            project_guide.set_guide(project, GUIDE)
        if project == "taken-away":
            project_guide.set_guide(project, None)
        server.asked = []
        row = _enqueue(project, *SAID["acme"])
        consolidate._drain_ingest_queue()
        assert _row(row)[0] == "extracted"
        assert _metas(project) and "guide" not in json.dumps(_metas(project))
        assert server.systems("acme")["reader"] == {READER}
        asked[project] = [json.dumps(request) for request in server.asked]
    assert asked["switched-off"] == asked["without"] == asked["taken-away"] != []


def test_the_switch_ignores_every_guide_and_keeps_it(server, mode, monkeypatch):
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)
    monkeypatch.setattr(settings, "kb_project_guides", False)
    _enqueue("acme")
    consolidate._drain_ingest_queue()
    assert server.systems("acme")["reader"] == {READER}
    assert server.systems("acme")["judge"] <= {JUDGE}
    shown = CliRunner().invoke(app, ["project", "guide", "acme"])
    assert GUIDE in shown.stdout
    assert "ignored, because KB_PROJECT_GUIDES=false" in shown.stderr


def test_a_reader_that_is_asked_again_has_the_guide_too(server, monkeypatch):
    _use(monkeypatch, "one")
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)
    replies = ['{"items": [{"title": "a "quote" too many"}]}', _reads(PRIMARY, SAID["acme"][0])]
    server.reads = lambda model, text: replies.pop(0)
    row = _enqueue("acme")
    consolidate._drain_ingest_queue()
    assert _row(row) == ("extracted", 1, 0)
    first, second = (request["messages"][0]["content"] for request in server.asked)
    assert first == READER_WITH_GUIDE
    assert second.startswith(READER_WITH_GUIDE) and len(second) > len(first), "and the hint"


def test_the_readers_of_the_way_back_have_it_as_well(server, monkeypatch):
    """When the cohort cannot be prepared, each window is read by itself."""
    _use(monkeypatch, "live")
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)
    looked_up: list[str] = []
    real = project_guide.for_prompt
    monkeypatch.setattr(
        project_guide, "for_prompt", lambda name: looked_up.append(name) or real(name)
    )

    def broken(*_a, **_k):
        raise RuntimeError("no cohort tonight")

    monkeypatch.setattr(cohort.ensemble, "prefetch_extractions", broken)
    row = _enqueue("acme")
    consolidate._drain_ingest_queue()
    assert _row(row)[0] == "extracted"
    assert server.systems("acme") == {"reader": {READER_WITH_GUIDE}, "judge": {JUDGE_WITH_GUIDE}}
    assert looked_up == ["acme"], "once for a session, whatever becomes of it"


# --- what it cannot do ----------------------------------------------------------------------


def test_a_note_that_quotes_the_guide_is_refused(server, mode):
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)
    line = GUIDE.splitlines()[0]
    assert not quote_rules.points_nowhere(line, ""), "it is refused for where it stands"
    server.reads = lambda model, text: json.dumps({"items": [_note(line), _note(SAID["acme"][0])]})
    row = _enqueue("acme")
    consolidate._drain_ingest_queue()
    status, saved, rejected = _row(row)
    assert (status, saved) == ("extracted", 1)
    assert rejected == (2 if mode == "live" else 1), "one for each reader"
    assert "waterworks" not in json.dumps([m["quote"] for m in _metas("acme")])
    with db.connect() as conn:
        (detail,) = conn.execute("SELECT detail FROM review_queue").fetchone()
    assert "ungrounded quote" in json.dumps(detail)


def test_a_changed_guide_has_nothing_read_again(server, monkeypatch):
    """The checkpoint of a half-read session knows its windows by their text alone."""
    _use(monkeypatch, "live")
    items.set_project("acme")
    parts = [f"User: part {n} of a long day\nAssistant: ok\n" for n in range(4)]
    monkeypatch.setattr(prep, "_fit_windows", lambda text: list(parts))
    row = _enqueue("acme")

    def night(guide: str, unreadable: str = "") -> list[str]:
        """The texts that the first reader was asked, with ``guide`` in each request."""
        project_guide.set_guide("acme", guide)
        server.asked = []
        server.reads = lambda _m, text: "no JSON" if text == unreadable else '{"items": []}'
        consolidate._drain_ingest_queue()
        assert all(r["messages"][0]["content"].count(guide) == 1 for r in server.asked)
        return [r["messages"][1]["content"] for r in server.asked if r["model"] == PRIMARY]

    assert set(night(GUIDE, unreadable=parts[2])) == set(parts)
    assert _row(row)[0] == "failed", "to be tried again tomorrow"
    with db.connect() as conn:
        (meta,) = conn.execute("SELECT meta FROM ingest_queue").fetchone()
    done = ingest_queue.window_checkpoint(meta)["done"]
    assert done == [ingest_queue.window_hash(part) for part in parts[:2]]

    assert night("acme builds pumps. Keep every limit.") == parts[2:]
    assert _row(row)[0] == "extracted"


def test_a_guide_that_cannot_be_looked_up_costs_nothing_else(server, mode, monkeypatch, caplog):
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)

    def broken():
        raise psycopg.OperationalError("the connection is lost")

    monkeypatch.setattr(project_guide, "connect", broken)
    assert project_guide.for_prompt("acme") == ""
    caplog.clear()
    row = _enqueue("acme")
    with caplog.at_level(logging.WARNING, logger="kbcore.project_guide"):
        consolidate._drain_ingest_queue()
    assert _row(row)[0] == "extracted" and _metas("acme")
    assert server.systems("acme")["reader"] == {READER}
    (warning,) = [r for r in caplog.records if r.name == "kbcore.project_guide"]
    assert "no guide for the texts of acme" in warning.getMessage()


def test_a_project_that_nobody_registered_has_no_guide_and_no_warning(caplog):
    assert project_guide.for_prompt("acmee") == ""
    assert not caplog.records


@pytest.mark.parametrize(
    "line",
    ["HBRG is the half-bridge board; keep every limit we set. ", "每一个限制值都值得保留。"],
    ids=["few tokens", "a token for each character"],
)
def test_the_longest_guide_leaves_the_cut_as_it_is(line):
    """A session is cut without a look at the guide. That is safe: a prompt loses its beginning
    only when it is longer than the context, and a full window with the longest guide still
    leaves close to half of the context for the answer."""
    longest = (line * 90)[: project_guide.MAX_CHARS]
    window, *more = _fit_windows("One more line of a very long session, word after word.\n" * 2000)
    assert more, "the first window is a full one"
    for system in (
        guide_prompt.for_reader(llm.SYSTEM_PROMPT, longest),
        guide_prompt.for_judge(llm_verify._VERIFY_SYSTEM, longest),
    ):
        assert system.endswith(longest)
        tokens = (count_tokens(system) + count_tokens(window)) * TOKENIZER_SAFETY
        assert tokens < settings.kb_llm_num_ctx * 0.55


# --- what a note keeps of it, and old texts -------------------------------------------------


def test_a_note_keeps_the_mark_of_its_readers_guide(server, mode):
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)
    _enqueue("acme")
    _enqueue("globex")
    consolidate._drain_ingest_queue()
    mark = guide_prompt.mark(GUIDE)
    assert len(mark) == 8 and mark != guide_prompt.mark(GUIDE + ".")
    notes = _metas("acme")
    assert len(notes) == (2 if mode == "live" else 1)
    assert {note["extraction_pipeline"]["guide"] for note in notes} == {mark}
    assert _metas("globex") and "guide" not in json.dumps(_metas("globex"))
    shown = CliRunner().invoke(app, ["project", "guide", "acme"])
    assert shown.stderr.strip().endswith(f"mark {mark}")


def test_an_old_text_is_read_again_with_today_s_guide(server, mode):
    items.set_project("acme")
    _enqueue("acme")
    consolidate._drain_ingest_queue()
    assert server.systems("acme")["reader"] == {READER}
    project_guide.set_guide("acme", GUIDE)
    for shadow in (True, False):
        server.asked = []
        result = reprocess.reprocess(project="acme", shadow=shadow)
        assert (result["sources_seen"], result["errors"]) == (1, 0), result
        assert server.systems("acme")["reader"] == {READER_WITH_GUIDE}
        assert server.systems("acme")["judge"] <= {JUDGE_WITH_GUIDE}


def test_a_session_that_the_owner_has_read_at_once_has_it_too(server, mode, tmp_path):
    items.set_project("acme")
    project_guide.set_guide("acme", GUIDE)
    file = tmp_path / "session.jsonl"
    file.write_text(_transcript(*SAID["acme"]), encoding="utf-8")
    ran = CliRunner().invoke(app, ["ingest-session", str(file), "--project", "acme"])
    assert ran.exit_code == 0, ran.output
    assert server.systems("acme")["reader"] == {READER_WITH_GUIDE}
    assert _metas("acme")
