"""The nightly drain re-windows a coalesced group to fit the extractor's context.

``ingest_queue.pending_groups`` promised the caller "concatenates, assembles
ONCE, and re-windows the assembled text". The drain did the first two and not the
third: a coalesced session became ONE prompt, Ollama truncated it to num_ctx/2
tokens keeping only the first 4, and the extraction system prompt was what went
over the side (measured 2026-07-31: a 1,034,082-token prompt truncated to 8,194,
"truncating input prompt" x13 in journald). The model was handed an
instruction-less tail slice and returned nothing, with a 200 and no error.

These tests pin the split, its budget, the tripwire that keeps a truncation LOUD,
and the group-wide flip/failure semantics that must survive being spread over N
extraction calls.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import UTC, datetime

import pytest
from psycopg.types.json import Jsonb

from kbcore import ingest_queue, queue_checkpoint, queue_guard, session_copies
from kbcore.chunk import count_tokens
from kbcore.config import settings
from kbcore.db import transaction
from kbcore.errors import ExtractionFailed, ExtractorUnavailable
from kbworker import allocator, cohort, consolidate, drainloop, drainstats, sessions
from tests.test_session_records import jsonl, tool_result, user


def _group(uri: str, text: str, n_rows: int = 1) -> dict:
    """A pending_groups-shaped group whose rows concatenate to ``text``."""
    step = max(1, len(text) // n_rows)
    parts = [text[i : i + step] for i in range(0, len(text), step)] or [""]
    return {
        "uri": uri,
        "rows": [
            {
                "id": 100 + i,
                "project": "p",
                "kind": "session",
                "content": part,
                "meta": {"source_uri": uri},
            }
            for i, part in enumerate(parts)
        ],
    }


def _prose(kb_size: int) -> str:
    line = "User: tell me about the drain\nAssistant: it windows the transcript now\n"
    return line * ((kb_size * 1000) // len(line) + 1)


# --------------------------------------------------------------- the budget


def test_the_budget_is_derived_from_num_ctx_and_is_conservative():
    """The window budget is num_ctx/2 TOKENS (conservative: Ollama cuts only past num_ctx-1)
    minus the room of the system prompt."""
    assert settings.kb_llm_num_ctx == 16384, "default changed — recheck the numbers below"
    assert consolidate.window_budget_tokens() == 7168
    assert consolidate._token_ceiling() == 6233


def test_a_bigger_context_buys_bigger_windows(monkeypatch):
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 32768)
    assert consolidate._token_ceiling() > 2 * 6233


def test_a_tiny_context_cannot_produce_absurd_windows(monkeypatch):
    """num_ctx below the prompt overhead would compute a negative budget and
    shred every transcript into unusable slivers."""
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 512)
    assert consolidate._token_ceiling() == int(512 / consolidate.TOKENIZER_SAFETY)


# ------------------------------------------------------------- the windowing


def test_a_coalesced_group_is_split_into_windows_that_fit():
    jobs = consolidate._assemble_jobs([_group("sess:big", _prose(200), n_rows=8)])

    assert len(jobs) > 1, "the group was submitted whole — this is the truncation bug"
    for job in jobs:
        assert count_tokens(job["text"]) <= consolidate._token_ceiling(), "a window overflows"


def test_the_whole_transcript_survives_the_split():
    """A window boundary must not eat content: truncation-by-windowing would be
    the same data loss with a nicer name."""
    text = _prose(120)
    jobs = consolidate._assemble_jobs([_group("sess:whole", text)])
    # assemble_text strips the blob's outer whitespace; nothing else may go.
    assert "".join(j["text"] for j in jobs) == text.strip()


def test_each_window_has_the_time_of_its_last_spoken_record(monkeypatch):
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 3000)
    raw = jsonl(
        user("The relay is live today.", timestamp="2026-12-01T10:00:00Z"),
        user("The pump is live too.", timestamp="2026-12-03T01:00:00+03:00"),
        user("word " * 1200, timestamp="2026-12-04T12:00:00Z"),
        user("The switch is off.", timestamp="2026-12-05T15:00:00Z"),
        tool_result("done", timestamp="2026-12-06T16:00:00Z"),
    )
    group = _group("session:relay", raw, n_rows=2)
    for row in group["rows"]:
        row["created_at"] = datetime(2026, 12, 9, tzinfo=UTC)
    jobs = consolidate._assemble_jobs([group])
    assert len(jobs) >= 4
    first, *middle, last = [job["extra_meta"]["said_at"] for job in jobs]
    assert first == "2026-12-02T22:00:00+00:00"
    assert set(middle) == {"2026-12-04T12:00:00+00:00"}
    assert last == "2026-12-05T15:00:00+00:00"


@pytest.mark.parametrize("transcript", [True, False])
def test_without_times_each_piece_keeps_its_own_arrival(monkeypatch, transcript):
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 3000)
    piece = "word " * 600
    raw = jsonl(user(piece)) if transcript else f"  {piece}\n"
    group = _group("session:relay", raw * 2, n_rows=2)
    for day, row in enumerate(group["rows"], 1):
        row["created_at"] = datetime(2026, 12, day, tzinfo=UTC)
    jobs = consolidate._assemble_jobs([group])
    assert jobs[0]["extra_meta"]["said_at"] == "2026-12-01T00:00:00+00:00"
    assert jobs[-1]["extra_meta"]["said_at"] == "2026-12-02T00:00:00+00:00"


def test_leaving_out_a_copy_keeps_the_arrival_of_the_next_piece(monkeypatch):
    first = datetime(2026, 12, 1, tzinfo=UTC)
    second = datetime(2026, 12, 2, tzinfo=UTC)
    monkeypatch.setattr(session_copies, "connect", nullcontext)
    monkeypatch.setattr(queue_guard, "newest_piece", lambda conn, uri: (1, first))
    copy = user("Copied.", timestamp=first.isoformat(), forkedFrom={"sessionId": "original"})
    group = _group("session:fork", "xx", n_rows=2)
    group["group_uri"] = "session:fork"
    group["rows"][0].update(content=jsonl(copy, user("One.")), created_at=first)
    group["rows"][1].update(content=jsonl(user("Two.")), created_at=second)
    (job,) = consolidate._assemble_jobs([group])
    assert job["text"] == "One.\n\nTwo."
    assert job["extra_meta"]["said_at"] == second.isoformat()


def test_a_small_group_is_still_exactly_one_job():
    jobs = consolidate._assemble_jobs([_group("sess:small", "User: hi\nAssistant: hello\n")])
    assert len(jobs) == 1
    assert jobs[0]["key"] == "sess:small", "a single-window group must keep its plain cohort key"
    assert "window" not in jobs[0]["detail"], "no window bookkeeping when there is one window"


def test_every_window_carries_the_same_group_identity():
    jobs = consolidate._assemble_jobs([_group("sess:ident", _prose(150), n_rows=4)])
    ids = jobs[0]["ids"]

    assert len({j["uri"] for j in jobs}) == 1, "windows must share the group's source uri"
    assert all(j["ids"] == ids for j in jobs)
    assert all(j["group"] is jobs[0]["group"] for j in jobs), "windows must share ONE group state"
    assert all(j["detail"]["ingest_queue_id"] == jobs[0]["detail"]["ingest_queue_id"] for j in jobs)
    assert [j["detail"]["window"] for j in jobs] == list(range(len(jobs)))
    assert all(j["detail"]["windows"] == len(jobs) for j in jobs)


def test_each_window_gets_its_OWN_cohort_key():
    """The cohort maps prefetched extractions and plans by key. Two windows
    sharing a key would hand one window its neighbour's extraction."""
    jobs = consolidate._assemble_jobs([_group("sess:keys", _prose(150), n_rows=2)])
    keys = [j["key"] for j in jobs]
    assert len(set(keys)) == len(keys), f"duplicate cohort keys: {keys}"


# ---------------------------------------------------------------- tripwire


def test_the_tripwire_fires_on_an_oversized_submission(caplog):
    """Measured in TOKENS now: the byte version was the bug (dense content runs
    at 1.2-2.1 bytes/token and sailed under a byte check while overflowing)."""
    with caplog.at_level(logging.WARNING, logger="kbworker.consolidate"):
        fired = consolidate._warn_if_oversized("j1", "word " * 2_000, 500)
    assert fired is True
    assert "TRUNCATION RISK" in caplog.text
    assert "j1" in caplog.text


def test_dense_content_cannot_slip_under_the_token_ceiling():
    """THE VERIFIER'S REPRODUCTION, pinned. base64 runs ~1.23 bytes/token, so a
    byte-budget-full window decodes to ~2x the context ceiling; every emitted
    window must fit by REAL count, not by estimate."""
    import base64
    import random

    rng = random.Random(42)
    dense = base64.b64encode(bytes(rng.randrange(256) for _ in range(90_000))).decode()
    windows = consolidate._fit_windows(dense)
    ceiling = consolidate._token_ceiling()
    assert len(windows) > 1
    for w in windows:
        assert count_tokens(w) <= ceiling, "a dense window still overflows the context"


def test_the_token_ceiling_keeps_a_qwen_mismatch_margin():
    """cl100k is not qwen3's tokenizer; the ceiling must sit visibly below the
    raw budget so a counting mismatch cannot overflow."""
    assert consolidate._token_ceiling() < consolidate.window_budget_tokens()


def test_the_tripwire_is_silent_for_windows_the_splitter_produced(caplog):
    with caplog.at_level(logging.WARNING, logger="kbworker.consolidate"):
        jobs = consolidate._assemble_jobs([_group("sess:quiet", _prose(300), n_rows=6)])
    assert len(jobs) > 1
    assert "TRUNCATION RISK" not in caplog.text


# -------------------------------------------------- group flip / failure (DB)


@pytest.fixture()
def big_row(kb):
    """One queued submission far larger than a single extraction window."""
    res = ingest_queue.enqueue("qwin", _prose(100), kind="session")
    assert res.id is not None
    return res.id


def _status(qid: int) -> tuple[str, int, int]:
    from kbcore.db import connect

    with connect() as conn:
        return conn.execute(
            "SELECT status, saved_count, rejected_count FROM ingest_queue WHERE id = %s", (qid,)
        ).fetchone()


def test_the_group_flips_only_after_every_window_is_processed(kb, big_row, monkeypatch):
    """A partial flip would strand the unextracted tail of a session forever."""
    seen: list[str] = []

    def fake(text, project, uri, **kw):
        seen.append(text)
        assert _status(big_row)[0] == "pending", "the group flipped before its last window"
        return 1, 0

    monkeypatch.setattr(sessions, "extract_and_ingest", fake)
    drained, saved = consolidate._drain_ingest_queue()

    assert len(seen) > 1, "the oversized row was not windowed"
    assert (drained, saved) == (1, len(seen)), "rows are counted once, saved counts every window"
    assert _status(big_row) == ("extracted", len(seen), 0), "the group's totals are cumulative"


def test_a_drained_group_is_not_re_drained(kb, big_row, monkeypatch):
    """Invariant 3: the queue is the checkpoint, and a finished group leaves it."""
    monkeypatch.setattr(sessions, "extract_and_ingest", lambda *a, **k: (1, 0))
    consolidate._drain_ingest_queue()
    assert consolidate._drain_ingest_queue() == (0, 0)


def _yesterday(qid: int) -> None:
    """The calendar turns: a content-failed row is not drainable again until the civil day does
    (the per-DAY attempt budget, review #4 — pinned in tests/test_drain_refill.py)."""
    with transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET processed_at = processed_at - interval '1 day' WHERE id = %s",
            (qid,),
        )


@pytest.fixture()
def one_bad_window(kb, monkeypatch):
    """``one_bad_window(place)`` queues a session of several windows, all with their own text, of
    which nobody can read the one at ``place``. Returns its row, all windows and what is read."""
    monkeypatch.setattr(consolidate, "should_stop", lambda: None)
    monkeypatch.setattr(settings, "kb_tail_reserve_minutes", 0)

    def queue(place: int) -> tuple[int, list[str], list[str]]:
        text = "".join(f"User: what is step {i}\nAssistant: it opens {i}\n" for i in range(4000))
        qid = ingest_queue.enqueue("qbad", text, kind="session", source_uri="session:big").id
        windows = [job["text"] for job in consolidate._assemble_jobs(ingest_queue.pending_groups())]
        assert len(set(windows)) == len(windows) > 4, "setup: each window has a text of its own"
        bad, read = windows[place], []

        def extract(text, project, uri, **kw):
            read.append(text)
            if text == bad:
                raise ExtractionFailed("unparseable model output")
            return 1, 0

        monkeypatch.setattr(sessions, "extract_and_ingest", extract)
        return qid, windows, read

    return queue


@pytest.mark.parametrize("place", [0, 2, -1])
def test_a_window_that_nobody_can_read_does_not_stop_the_others(one_bad_window, place):
    """December 2026: the models fell into a loop on one window of a session. It failed the
    session on three nights before any other window was read, and then 28 of 44 were given up."""
    from kbworker import digest, digest_short

    qid, windows, read = one_bad_window(place)
    drained, saved = consolidate._drain_ingest_queue()
    assert read == windows and (drained, saved) == (0, len(windows) - 1)
    assert _status(qid)[0] == "failed", "it is not read to its end"

    for _night in range(ingest_queue.MAX_ATTEMPTS - 1):
        assert consolidate._COHORT_STATS["attempts_cap_retirements"] == 0
        read.clear()
        _yesterday(qid)
        assert consolidate._drain_ingest_queue() == (0, 0)
        assert read == [windows[place]], "the others are banked"
    stats = consolidate._COHORT_STATS
    assert (stats["content_failures"], stats["attempts_cap_retirements"]) == (1, 1)
    assert stats["cohort_windows_unreadable"] == 1
    given_up = f"qbad::session:big (1 of {len(windows)} windows not read)"
    assert f"drain: 1 group(s) retired at attempts cap: {given_up}" in digest.digest_lines(stats)
    assert (
        f"Needs you: the KB gave up on 1 session after several tries: {given_up}"
        in digest_short.short_lines(stats)
    )
    _yesterday(qid)
    assert consolidate._drain_ingest_queue() == (0, 0), "and it is not offered again"


def test_a_window_that_can_be_read_after_all_ends_the_session(one_bad_window, monkeypatch):
    qid, windows, read = one_bad_window(1)
    consolidate._drain_ingest_queue()
    _yesterday(qid)
    monkeypatch.setattr(sessions, "extract_and_ingest", lambda *a, **k: (1, 0))
    assert consolidate._drain_ingest_queue() == (1, 1)
    assert _status(qid) == ("extracted", len(windows), 0), "the totals of both nights"


def test_without_the_memory_of_windows_the_first_failure_ends_the_night(
    one_bad_window, monkeypatch
):
    """Every other window would be read again on each of the three nights."""
    monkeypatch.setattr(settings, "kb_drain_window_checkpoint", False)
    qid, windows, read = one_bad_window(1)
    consolidate._drain_ingest_queue()
    assert read == windows[:2] and _status(qid)[0] == "failed"


def test_an_outage_behind_a_bad_window_puts_the_session_off(one_bad_window, monkeypatch):
    """It is waiting then, not failed, and the next night goes on where this one stopped."""
    qid, windows, read = one_bad_window(0)
    extract = sessions.extract_and_ingest

    def then_nobody_answers(text, *args, **kw):
        if text == windows[2]:
            raise ExtractorUnavailable("ollama restarting")
        return extract(text, *args, **kw)

    monkeypatch.setattr(sessions, "extract_and_ingest", then_nobody_answers)
    consolidate._drain_ingest_queue()
    assert read == windows[:2] and _status(qid)[0] == "pending"
    stats = consolidate._COHORT_STATS
    assert (stats["cohort_windows_unreadable"], stats["content_failures"]) == (1, 0)
    monkeypatch.setattr(sessions, "extract_and_ingest", extract)
    read.clear()
    consolidate._drain_ingest_queue()
    assert read == [windows[0], *windows[2:]] and _status(qid)[0] == "failed"


def test_any_other_error_fails_the_whole_group_and_skips_the_rest(kb, big_row, monkeypatch):
    """Nobody knows what it means for the windows behind it, so they wait for the next night."""
    calls: list[str] = []

    def fake(text, project, uri, **kw):
        calls.append(text)
        if len(calls) == 2:
            raise RuntimeError("the disk is full")
        return 1, 0

    monkeypatch.setattr(sessions, "extract_and_ingest", fake)
    consolidate._drain_ingest_queue()

    assert len(calls) == 2, "windows kept extracting after the group had already failed"
    assert _status(big_row)[0] == "failed", "the whole group was not failed by its bad window"
    _yesterday(big_row)
    assert any(r["id"] == big_row for g in ingest_queue.pending_groups() for r in g["rows"]), (
        "one failure retired the group instead of spending one attempt"
    )


def _live_cohorts_of_two(monkeypatch) -> list[list[str]]:
    """Real cohorts of two jobs; records the uri of every job the models would read."""
    monkeypatch.setattr(settings, "kb_extract_ensemble", "qwen3:14b")
    monkeypatch.setattr(settings, "kb_ensemble_shadow", False)
    monkeypatch.setattr(settings, "kb_drain_cohort", 2)
    prepared: list[list[str]] = []

    def prepare(batch):
        prepared.append([job["uri"] for job in batch])
        return {}, {}

    monkeypatch.setattr(consolidate, "_cohort_prepare", prepare)
    return prepared


def test_the_models_never_read_the_later_cohorts_of_a_failed_group(kb, monkeypatch):
    """The extractors and judges run per cohort, before the per-job skip: after a failure
    the rest of a big session was still read, up to hours, and thrown away. A session
    behind it is read as usual."""
    prepared = _live_cohorts_of_two(monkeypatch)
    monkeypatch.setattr(consolidate, "should_stop", lambda: None)
    monkeypatch.setattr(settings, "kb_tail_reserve_minutes", 0)
    big = ingest_queue.enqueue("qfail", _prose(150), kind="session", source_uri="session:big")
    small = ingest_queue.enqueue(
        "qfail", "User: hi\nAssistant: yes", kind="session", source_uri="session:small"
    )
    jobs = consolidate._assemble_jobs(ingest_queue.pending_groups())
    assert len(jobs) > 5, "setup: the big session must span several cohorts"

    def fake(text, project, uri, **kw):
        if uri == "session:big":
            raise RuntimeError("the disk is full")
        return 1, 0

    monkeypatch.setattr(sessions, "extract_and_ingest", fake)
    drained, _saved = consolidate._drain_ingest_queue()

    assert prepared == [["session:big"] * 2, ["session:small"]]
    assert (drained, _status(small.id)[0]) == (1, "extracted")
    assert _status(big.id)[0] == "failed"


@pytest.fixture()
def three_sessions(kb, monkeypatch) -> tuple[dict[str, int], list[str]]:
    """Two long sessions and a small one behind them, with turns of two windows. The second value
    fills up with the name of the session of every window that is read."""
    monkeypatch.setattr(drainloop, "TURN_WINDOWS", 2)
    monkeypatch.setattr(consolidate, "should_stop", lambda: None)
    monkeypatch.setattr(settings, "kb_tail_reserve_minutes", 0)
    ids, read = {}, []
    lines = [f"User: what is step {i}\nAssistant: it reads window {i}\n" for i in range(3500)]
    texts = {"long": "".join(lines), "second": "".join(lines[500:]), "small": lines[0]}
    for age, (name, text) in zip((3, 2, 1), texts.items(), strict=True):
        ids[name] = ingest_queue.enqueue(
            "qturn", text, kind="session", source_uri=f"session:{name}"
        ).id
        with transaction() as conn:
            conn.execute(
                "UPDATE ingest_queue SET created_at = now() - make_interval(hours => %s) "
                "WHERE id = %s",
                (age, ids[name]),
            )

    def extract(text, project, uri, **kw):
        read.append(uri.removeprefix("session:"))
        return 1, 0

    monkeypatch.setattr(sessions, "extract_and_ingest", extract)
    return ids, read


def _windows_of(name: str) -> int:
    jobs = consolidate._assemble_jobs(ingest_queue.pending_groups())
    return sum(job["uri"] == f"session:{name}" for job in jobs)


def test_long_sessions_take_turns(three_sessions):
    """A session of 100 MB filled the whole night, and the small ones behind it waited for days."""
    ids, read = three_sessions
    windows = [_windows_of(name) for name in ids]
    assert min(windows[:2]) > 4, "setup: both must need more than two turns"

    drained, saved = consolidate._drain_ingest_queue()

    assert read[:9] == ["long"] * 2 + ["second"] * 2 + ["small"] + ["long"] * 2 + ["second"] * 2
    assert [read.count(name) for name in ids] == windows, "every window once"
    assert (drained, saved) == (3, len(read))
    assert {_status(qid)[0] for qid in ids.values()} == {"extracted"}


def test_a_night_that_ends_keeps_what_was_read_in_a_turn(three_sessions, monkeypatch):
    ids, read = three_sessions
    windows = [_windows_of(name) for name in ids]
    _live_cohorts_of_two(monkeypatch)
    asked: list[int] = []

    def stop_when_all_had_a_turn():
        asked.append(1)
        return "deadline" if "small" in read else None

    monkeypatch.setattr(consolidate, "should_stop", stop_when_all_had_a_turn)
    consolidate._drain_ingest_queue()
    assert read == ["long"] * 2 + ["second"] * 2 + ["small"]
    assert consolidate._COHORT_STATS["deadline_deferred_jobs"] == sum(windows) - 5
    assert [_status(qid)[0] for qid in ids.values()] == ["pending", "pending", "extracted"]

    monkeypatch.setattr(consolidate, "should_stop", lambda: None)
    consolidate._drain_ingest_queue()
    assert [read.count(name) for name in ids] == windows, "nothing twice, nothing left out"


def test_the_next_night_begins_with_who_had_no_turn(three_sessions, monkeypatch):
    """In the order of arrival the long ones took every night, and the small one waited on."""
    ids, read = three_sessions
    _live_cohorts_of_two(monkeypatch)
    monkeypatch.setattr(
        consolidate, "should_stop", lambda: "deadline" if "second" in read else None
    )
    consolidate._drain_ingest_queue()
    assert read == ["long"] * 2 + ["second"] * 2

    read.clear()
    monkeypatch.setattr(consolidate, "should_stop", lambda: "deadline" if len(read) > 3 else None)
    consolidate._drain_ingest_queue()
    assert read == ["small"] + ["long"] * 2 + ["second"] * 2
    assert _status(ids["small"])[0] == "extracted"


@pytest.mark.parametrize("at", [None, "", "yesterday or so", 7, {"day": 1}])
def test_a_turn_without_a_readable_time_counts_as_none(three_sessions, at):
    ids, _ = three_sessions
    with transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET meta = meta || %s WHERE id = %s",
            (Jsonb({queue_checkpoint.CHECKPOINT_KEY: {"at": at}}), ids["long"]),
        )
    order = [g["source_uri"].removeprefix("session:") for g in ingest_queue.pending_groups()]
    assert order == ["long", "second", "small"], "by arrival, and no error"


def test_a_session_that_fails_in_its_turn_gets_no_other(three_sessions, monkeypatch):
    ids, read = three_sessions

    def extract(text, project, uri, **kw):
        read.append(uri.removeprefix("session:"))
        if read[-1] == "long":
            raise RuntimeError("the disk is full")
        return 1, 0

    monkeypatch.setattr(sessions, "extract_and_ingest", extract)
    consolidate._drain_ingest_queue()
    assert read.count("long") == 1 and _status(ids["long"])[0] == "failed"
    assert _status(ids["second"])[0] == _status(ids["small"])[0] == "extracted"


def test_one_window_alone_is_judged_by_what_the_run_saw_before(monkeypatch):
    """A text that the primary cannot read, left alone in its cohort, passed for an outage: ten
    nights instead of three attempts, and an alert on each. The windows that would have
    proved the model alive are often left out now, because their session failed."""
    primary = settings.kb_extract_model
    replies: list[list[dict]] = []
    drainstats.reset_cohort_stats(2)
    monkeypatch.setattr(cohort.ensemble, "prefetch_extractions", lambda texts: replies.pop(0))

    def no_plan(*_a, **_k):
        raise ExtractionFailed("not what is tested here")

    monkeypatch.setattr(cohort.ensemble, "plan_ensemble", no_plan)

    def alive(*pre: dict) -> bool:
        replies.append(list(pre))
        jobs = [
            {"key": f"k{n}", "text": "t", "project": "p", "uri": "u", "branch": None, "detail": {}}
            for n in range(len(pre))
        ]
        cohort._cohort_prepare(jobs)
        (verdict,) = {job["primary_alive"] for job in jobs}
        return verdict

    assert alive({}) is False, "the first window of a run proves nothing"
    looped = cohort.ensemble.Replies({"another": []}, unusable=[primary])
    assert alive({primary: []}, looped, {"another": []}) is True
    assert alive({}) is True, "it answered a moment ago: this text is the problem"
    assert alive({}, {"another": []}) is False, "several without its reply: it is gone"
    assert alive({}, looped) is True, "it did answer, and these may be what is left of a session"
    assert alive({}, looped, {}, looped) is False, "nothing usable for a whole cohort: broken"
    assert alive({}) is False
    assert alive({primary: []}) is True, "and it is back"
    assert consolidate._COHORT_STATS["cohort_jobs"] == 15
    assert consolidate._COHORT_STATS["cohort_jobs_read"] == 8, "read by any model at all"
    assert consolidate._COHORT_STATS["cohort_jobs_without_primary"] == 2, "not in an outage"


def test_only_open_windows_count_as_deferred_and_reach_the_tail_reserve(kb, monkeypatch):
    """The windows of a failed group are not waiting for the next cohort."""
    _live_cohorts_of_two(monkeypatch)
    failed = ingest_queue.enqueue("qdef", _prose(70), kind="session", source_uri="session:a")
    waiting = ingest_queue.enqueue("qdef", _prose(80), kind="session", source_uri="session:b")
    with transaction() as conn:  # the failing session is the older one, so it goes first
        conn.execute(
            "UPDATE ingest_queue SET created_at = now() - interval '2 hours' WHERE id = %s",
            (failed.id,),
        )
    jobs = consolidate._assemble_jobs(ingest_queue.pending_groups())
    n_a = sum(job["uri"] == "session:a" for job in jobs)
    n_b = len(jobs) - n_a
    assert n_a > 2 and n_b > 2, "setup: both sessions must reach into later cohorts"

    asked: list[list[int]] = []

    class _Reserve:
        def deny_reason(self, remaining):
            asked.append([len(batch) for batch in remaining])
            return "tail reserve"

        def record(self, jobs, seconds):
            pass

    monkeypatch.setattr(allocator.TailReserve, "for_run", classmethod(lambda cls: _Reserve()))
    monkeypatch.setattr(consolidate, "should_stop", lambda: None)

    def fake(text, project, uri, **kw):
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(sessions, "extract_and_ingest", fake)
    consolidate._drain_ingest_queue()

    assert [sum(sizes) for sizes in asked] == [n_b] and 0 not in asked[0]
    assert consolidate._COHORT_STATS["deadline_deferred_jobs"] == n_b
    assert _status(waiting.id)[0] == "pending"


def test_a_connectivity_failure_mid_group_defers_without_burning_an_attempt(
    kb, big_row, monkeypatch
):
    calls: list[str] = []

    def fake(text, project, uri, **kw):
        calls.append(text)
        if len(calls) == 2:
            raise ExtractorUnavailable("ollama restarting")
        return 1, 0

    monkeypatch.setattr(sessions, "extract_and_ingest", fake)
    consolidate._drain_ingest_queue()

    from kbcore.db import connect

    with connect() as conn:
        status, attempts = conn.execute(
            "SELECT status, attempts FROM ingest_queue WHERE id = %s", (big_row,)
        ).fetchone()
    assert (status, attempts) == ("pending", 0), "an outage must not burn the row's retry budget"
    assert len(calls) == 2, "the remaining windows ran anyway after the group was deferred"
