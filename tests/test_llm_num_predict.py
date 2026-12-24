"""Every Ollama generation request carries an output-token cap (KB 68363).

2026-11-15: a granite4.1:8b judge reply never emitted EOS. Ollama context-shifted it
for 10 minutes (~30k tokens) into httpx's 600 s read timeout, kbcore.llm._chat read the
ReadTimeout as an OUTAGE, and kbworker.judging abandoned the model's 70 remaining
judgements; the draws are seeded per content, so a fail-closed judgement would have
deferred the same way every night. ``options.num_predict`` makes Ollama stop the reply
and answer 200 with ``done_reason="length"`` (probed on 0.40.11, also across context
shifts): a CONTENT failure. A reply stopped AT the cap ran away (at the default cap, past a
context shift) and reads as empty; one stopped by the context window keeps its JSON for the
caller's parser (salvage, a verdict whose object closed) while free text reads empty (a cut
summary must never be saved). Every cut is logged and counted for the run report.

No network: httpx.post is monkeypatched with scripted replies.
"""

from __future__ import annotations

import json
import logging

import pytest

from kbcore import llm, llm_caps, llm_verify
from kbcore.config import settings
from kbcore.errors import ExtractionFailed


class _Resp:
    def __init__(self, body: dict) -> None:
        self._body = body

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._body


def _reply(content: str, *, done_reason: str | None = "stop", eval_count: int = 40) -> _Resp:
    body = {"message": {"role": "assistant", "content": content}, "done": True}
    if done_reason is not None:
        body |= {"done_reason": done_reason, "eval_count": eval_count}
    return _Resp(body)


def _capped(content: str) -> _Resp:
    """Stopped by OUR cap: done_reason 'length' with eval_count at num_predict."""
    return _reply(content, done_reason="length", eval_count=settings.llm_num_predict)


def _item(n: int) -> dict:
    return {"type": "gotcha", "title": f"t{n}", "body": f"b{n}", "quote": f"q{n}", "tags": []}


@pytest.fixture
def script(monkeypatch):
    """Queue replies; each httpx.post pops the next one and records the payload."""
    state: dict = {"queue": [], "payloads": []}

    def post(url, *, json=None, timeout=None):
        state["payloads"].append(json)
        return state["queue"].pop(0)

    monkeypatch.setattr(llm.httpx, "post", post)
    monkeypatch.setattr(settings, "kb_extract_json_retry", 1)
    llm_caps.CUT_COUNTERS.clear()
    yield state
    llm_caps.CUT_COUNTERS.clear()


_SIMILAR = [{"id": 7, "title": "x", "similarity": 0.9, "status": "active"}]

# One call per generation path; each consumes ONE scripted reply (a 'stop' reply that
# parses, so no path re-asks).
_PATHS = {
    "extract_items": (lambda: llm.extract_items("a transcript"), '{"items": []}'),
    "chat": (lambda: llm.chat([{"role": "user", "content": "q"}]), "an answer"),
    "verify_item": (lambda: llm.verify_item("t", "b", "tr"), '{"supported": true, "reason": "r"}'),
    "summarize_items": (
        lambda: llm.summarize_items("topic", [{"title": "a", "body": "b"}]),
        "A summary.",
    ),
    "triage_extraction": (
        lambda: llm.triage_extraction({"title": "t", "body": "b"}, _SIMILAR, 0),
        '{"action": "keep", "dup_of": null, "rationale": "r"}',
    ),
    "evidence_side": (lambda: llm.evidence_side("a", "ab", "b", "bb", "c", "cb"), '{"side": "a"}'),
    "items_contradict": (
        lambda: llm.items_contradict("a", "ab", "b", "bb"),
        '{"contradict": false}',
    ),
}


@pytest.mark.parametrize("path", sorted(_PATHS))
def test_every_generation_path_sends_the_cap_by_default_the_context_window(script, path):
    call, content = _PATHS[path]
    script["queue"] = [_reply(content)]
    call()
    (payload,) = script["payloads"]
    assert payload["options"]["num_predict"] == settings.kb_llm_num_ctx
    assert payload["options"]["num_ctx"] == settings.kb_llm_num_ctx


@pytest.mark.parametrize(("knob", "sent"), [(0, "window"), (4096, 4096), (-1, None)])
def test_the_knob_lowers_the_cap_or_turns_it_off(script, monkeypatch, knob, sent):
    monkeypatch.setattr(settings, "kb_llm_num_predict", knob)
    script["queue"] = [_reply('{"items": []}'), _reply("an answer")]
    llm.extract_items("a transcript")
    llm.chat([{"role": "user", "content": "q"}])
    want = settings.kb_llm_num_ctx if sent == "window" else sent
    for payload in script["payloads"]:
        if want is None:  # the request exactly as it was before KB 68363
            assert "num_predict" not in payload["options"]
        else:
            assert payload["options"]["num_predict"] == want


def test_a_cut_judge_verdict_is_a_per_item_content_failure_never_an_outage(script, caplog):
    # ExtractionFailed stays per item in kbworker.judging; only ExtractorUnavailable
    # abandons (and, fail-closed, defers) the whole group.
    caplog.set_level(logging.WARNING, logger="kbcore.llm_caps")
    script["queue"] = [_capped('{"supported": true, "reason": "The transcript shows')] * 2
    with pytest.raises(ExtractionFailed):
        llm.verify_item("t", "b", "tr")
    assert llm_caps.take_counts() == {"chat_cap": 2}  # the first draw and the one re-ask
    assert "reply cut at the output cap" in caplog.text and "read as empty" in caplog.text


def test_a_window_cut_verdict_still_counts_but_a_capped_one_never_does(script):
    # Stopped by the window, the whole reply was written with the prompt in view: the
    # parser decides (a closed verdict object parses). Stopped AT the cap, it ran away — at
    # the default cap past a context shift, so even a well-formed verdict is not trusted.
    verdict = '{"supported": false, "reason": "no evidence"}' + " \n" * 40
    script["queue"] = [
        _reply(verdict, done_reason="length", eval_count=6800),
        _capped(verdict),
        _capped(verdict),
    ]
    assert llm.verify_item("t", "b", "tr") == {"supported": False, "reason": "no evidence"}
    with pytest.raises(ExtractionFailed):
        llm.verify_item("t", "b", "tr")
    assert llm_caps.take_counts() == {"chat_window": 1, "chat_cap": 2}


def test_cut_contradiction_and_evidence_replies_degrade_like_unparseable_ones(script):
    script["queue"] = [_capped('{"contradict": tr'), _capped('{"contradict"'), _capped('{"si')]
    assert llm.items_contradict("a", "ab", "b", "bb") is None  # no verdict, after one re-ask
    first, second = script["payloads"][:2]
    assert second["options"]["seed"] == first["options"]["seed"] + 1
    assert llm.evidence_side("a", "ab", "b", "bb", "c", "cb") is None  # no verdict (KB 68380)
    assert llm_caps.take_counts() == {"chat_cap": 3}


def test_a_capped_triage_reply_skips_the_row_even_with_a_whole_verdict_first(script):
    whole = '{"action": "reject_noise", "dup_of": null, "rationale": "chit-chat"}'
    script["queue"] = [_capped(whole + " \n" * 40), _capped(whole + " \n" * 40)]
    with pytest.raises(ExtractionFailed):  # run_triage rests the row: content, never an outage
        llm.triage_extraction({"title": "t", "body": "b"}, _SIMILAR, 0)
    assert llm_caps.take_counts() == {"chat_cap": 2}  # the production seed and the next one


_WHOLE_THEN_CUT = json.dumps({"items": [_item(1), _item(2)]})[:-2] + ', {"type": "note", "ti'


def test_a_window_cut_extraction_reply_keeps_its_whole_items(script):
    # Unlike a token-repeat abort (a 500 with no text), a window cut carries the text so
    # far, all of it written with the transcript in view: the re-ask + item salvage chain
    # (kbcore.llm_json) runs on it, as it always did.
    cut = _reply(_WHOLE_THEN_CUT, done_reason="length", eval_count=9000)
    script["queue"] = [cut, cut]
    assert llm.extract_items("a transcript") == [_item(1), _item(2)]
    first, second = script["payloads"]
    assert second["options"]["seed"] == first["options"]["seed"] + 1  # the ONE re-ask
    assert second["options"]["num_predict"] == first["options"]["num_predict"]
    assert llm_caps.take_counts() == {"extractor_window": 2}


def test_a_capped_extraction_reply_reads_empty_and_the_re_ask_decides(script):
    # Stopped AT the cap, the reply ran past a context shift: its late items were written
    # without the transcript (a reused quote would still pass the gate), so nothing of it is
    # salvaged. The seed+1 re-ask gets the row's chance; twice capped is attempts-bounded.
    script["queue"] = [_capped(_WHOLE_THEN_CUT), _reply(json.dumps({"items": [_item(3)]}))]
    assert llm.extract_items("a transcript") == [_item(3)]
    script["queue"] = [_capped(_WHOLE_THEN_CUT), _capped(_WHOLE_THEN_CUT)]
    with pytest.raises(ExtractionFailed):  # content: bounded by the attempts cap, never deferred
        llm.extract_items("a transcript")
    assert llm_caps.take_counts() == {"extractor_cap": 3}


def test_a_cut_free_text_reply_reads_as_empty(script):
    # A cut summary cannot be told from a whole one, so it must never be saved as one:
    # the summary step skips an empty body, deep search fails the job unsaved.
    script["queue"] = [_capped("The project decided to use a recursive mut")]
    assert llm.summarize_items("topic", [{"title": "a", "body": "b"}]) == ""
    assert llm_caps.take_counts() == {"chat_cap": 1}


def test_a_context_window_cut_is_counted_and_logged_as_a_window_cut(script, caplog):
    caplog.set_level(logging.WARNING, logger="kbcore.llm_caps")
    script["queue"] = [
        _reply("half an answer", done_reason="length", eval_count=6800),
        _reply('{"supported": true, "reason": "fine"}', done_reason="length", eval_count=6800),
    ]
    assert llm.chat([{"role": "user", "content": "q"}]) == ""  # free text: empty
    assert llm.verify_item("t", "b", "tr")["supported"] is True  # JSON: the parser decides
    assert llm_caps.take_counts() == {"chat_window": 2}
    assert caplog.text.count("reply cut at the context window") == 2
    assert "read as empty" in caplog.text and "the cut JSON goes to its parser" in caplog.text


@pytest.mark.parametrize("done_reason", ["stop", None])
def test_a_reply_that_ended_on_its_own_is_untouched_and_uncounted(script, done_reason):
    script["queue"] = [_reply("a whole answer", done_reason=done_reason)]
    assert llm.chat([{"role": "user", "content": "q"}]) == "a whole answer"
    assert llm_caps.take_counts() == {}


def test_take_counts_hands_over_once_then_resets(script):
    script["queue"] = [_capped("cut"), _capped("cut")]
    llm.chat([{"role": "user", "content": "q"}])
    llm.chat([{"role": "user", "content": "q"}])
    assert llm_caps.take_counts() == {"chat_cap": 2}
    assert llm_caps.take_counts() == {}


def test_the_run_report_carries_the_cuts_in_meta_only_and_resets_them(kb):
    from kbcore.db import connect
    from kbworker import run_report

    llm_caps.CUT_COUNTERS.clear()
    llm_caps.CUT_COUNTERS.update({"chat_cap": 1, "extractor_window": 2})
    first = run_report._write_report({"queued_drained": 1})
    second = run_report._write_report({"queued_drained": 1})  # nothing cut since
    with connect() as conn:
        rows = dict(
            (rid, (body, meta))
            for rid, body, meta in conn.execute(
                "SELECT id, body, meta FROM items WHERE id = ANY(%s)", ([first, second],)
            ).fetchall()
        )
    body, meta = rows[first]
    assert meta["llm_reply_cut"] == {"chat_cap": 1, "extractor_window": 2}
    assert "llm_reply_cut" not in body, "a dict is telemetry: meta only, never the indexed body"
    assert "llm_reply_cut" not in rows[second][1]
    assert llm_caps.CUT_COUNTERS == {}


def test_the_shipped_default_is_the_context_window():
    # conftest pins the knob to its CODE default for every test, so this is the one place
    # that default is pinned: production's .env predates the knob and runs on it.
    from kbcore.config_llm import LLMSettings

    assert LLMSettings.model_fields["kb_llm_num_predict"].default == 0
    assert settings.llm_num_predict == settings.kb_llm_num_ctx


def test_reset_run_stats_zeroes_the_fit_and_cut_counts_in_place():
    from kbcore import judge_fit
    from kbworker import run_report

    fit = judge_fit.FIT_STATS
    fit.update(dict.fromkeys(fit, 3))
    llm_caps.CUT_COUNTERS.update({"chat_window": 2})
    run_report.reset_run_stats()
    assert judge_fit.FIT_STATS is fit and set(fit.values()) == {0}  # same dict, zeroed
    assert llm_caps.CUT_COUNTERS == {}


def test_a_run_reports_only_its_own_cuts(kb, monkeypatch, tmp_path):
    """kb-worker is long-lived: a deep-search cut made before an on-demand run must not be
    booked to that run's report (consolidate.main resets the counts at its start)."""
    from kbworker import consolidate

    monkeypatch.setattr(settings, "kb_raw", tmp_path / "kbraw")
    monkeypatch.setattr(settings, "kb_eval_in_consolidation", False)
    monkeypatch.setattr(llm, "items_contradict", lambda *a, **k: False)
    llm_caps.CUT_COUNTERS.update({"chat_window": 3})  # left behind by an earlier job

    def summaries_with_a_cut(since, stop=None):  # one step of THIS run cuts one reply
        llm_caps.CUT_COUNTERS["chat_cap"] = llm_caps.CUT_COUNTERS.get("chat_cap", 0) + 1
        return 0

    monkeypatch.setattr(consolidate, "_summaries", summaries_with_a_cut)
    counts = consolidate.main()

    assert counts["llm_reply_cut"] == {"chat_cap": 1}, "its own cut, not the earlier job's"
    assert llm_caps.CUT_COUNTERS == {}


def test_a_lowered_cap_classifies_by_num_predict_not_the_window(script, monkeypatch):
    monkeypatch.setattr(settings, "kb_llm_num_predict", 4096)
    verdict = '{"supported": true, "reason": "fine"}'
    script["queue"] = [
        _reply(verdict + " \n" * 40, done_reason="length", eval_count=4096),  # at the cap
        _reply(verdict, done_reason="length", eval_count=4000),  # the window stopped it first
    ]
    assert llm.verify_item("t", "b", "tr")["supported"] is True  # from the second draw
    assert len(script["payloads"]) == 2, "the capped verdict was not trusted"
    assert llm_caps.take_counts() == {"chat_cap": 1, "chat_window": 1}


def test_a_short_question_has_a_smaller_cap_of_its_own(script, monkeypatch):
    limit = llm_verify.QUICK_REPLY_TOKENS
    for knob, sent in ((0, limit), (100, 100), (-1, limit)):
        monkeypatch.setattr(settings, "kb_llm_num_predict", knob)
        script["queue"] = [
            _reply('{"says": "aaaa', done_reason="length", eval_count=sent),
            _reply('{"differs": null, "supported": true}'),
        ]
        assert llm.quick_check("differs", "t", "b", "tr")["supported"] is True  # the second draw
        assert [p["options"]["num_predict"] for p in script["payloads"][-2:]] == [sent, sent]
    assert llm_caps.take_counts() == {"chat_cap": 3}


def test_a_length_cut_without_eval_count_reads_as_a_cap_cut(script):
    # Ollama omits eval_count only when it is 0; while a cap was sent, an unknown count is
    # treated as the cap (the safe side: nothing of it is trusted).
    script["queue"] = [_Resp({"message": {"content": '{"side": "a"}'}, "done_reason": "length"})]
    assert llm.evidence_side("a", "ab", "b", "bb", "c", "cb") is None
    assert llm_caps.take_counts() == {"chat_cap": 1}


def test_with_the_cap_off_a_window_cut_stays_content_never_an_outage(script, monkeypatch, caplog):
    # KB_LLM_NUM_PREDICT < 0 is the documented rollback: no num_predict is sent, but the
    # multimodal seats still stop at the window. Those cuts must stay content (a raise in
    # here would be booked by _chat as ExtractorUnavailable, the incident's outage).
    monkeypatch.setattr(settings, "kb_llm_num_predict", -1)
    caplog.set_level(logging.WARNING, logger="kbcore.llm_caps")
    script["queue"] = [
        _reply('{"supported": false, "reason": "x"}', done_reason="length", eval_count=6800),
        _reply("half an answer", done_reason="length", eval_count=6800),
    ]
    assert llm.verify_item("t", "b", "tr")["supported"] is False  # JSON: to the parser
    assert llm.chat([{"role": "user", "content": "q"}]) == ""  # free text: empty
    assert llm_caps.take_counts() == {"chat_window": 2}
    assert "cap none" in caplog.text
    assert all("num_predict" not in p["options"] for p in script["payloads"])
