"""What a fork took over from its original is neither stored nor read a second time, and no word is
lost by that. The records have the shape of real forks (24 December 2026); the words are invented.
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta

import pytest

from kbcore import db, fleet_flush, ingest_queue, queue_guard, session_copies
from kbcore.config import settings
from kbcore.session_records import SILENT_MAX_CHARS
from kbworker import backlog, digest_fleet_lines, digest_health_lines, drainstats, prep

START = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
ROOT, FORK, SECOND = "root-1", "fork-1", "fork-2"


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def said(words: str, minutes: float, session: str = ROOT, **more) -> dict:
    return {
        "type": "user",
        "uuid": f"{session}-{minutes}",
        "sessionId": session,
        "timestamp": at(minutes).isoformat().replace("+00:00", "Z"),
        "message": {"role": "user", "content": words},
        **more,
    }


def snapshot(size: int = 10) -> dict:
    """Bookkeeping, which a fork copies without a mark."""
    return {"type": "file-history-snapshot", "messageId": "m", "snapshot": "x" * size}


def copy_of(record: dict, session: str) -> dict:
    """``record`` as the fork ``session`` holds it."""
    if "uuid" not in record:
        return record
    source = {"sessionId": record["sessionId"], "messageUuid": record["uuid"]}
    new = {"uuid": f"{session}-of-{record['uuid']}", "sessionId": session, "forkedFrom": source}
    return record | new


def fork(records: list[dict], session: str) -> list[dict]:
    return [copy_of(r, session) for r in records]


def jsonl(records: list[dict]) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in records)


def arrives(records: list[dict] | str, session: str, minutes: float, project: str = "acme"):
    """The piece as the hook sends it, ``minutes`` after the start."""
    text = records if isinstance(records, str) else jsonl(records)
    uri = f"session:{session}"
    done = ingest_queue.enqueue(project, text, source_uri=uri)
    with db.transaction() as conn:
        if done.id is None:
            conn.execute(
                "UPDATE ingest_resend_events SET last_at = %s WHERE uri = %s",
                (at(minutes), queue_guard.copied_uri(uri)),
            )
        conn.execute(
            "UPDATE ingest_queue SET created_at = %s WHERE id = %s", (at(minutes), done.id)
        )
    return done


def night() -> list[str]:
    """What the models get to read of all that waits; the rows are done after it."""
    drainstats.reset_cohort_stats(1)
    jobs = prep._assemble_jobs(ingest_queue.pending_groups(limit=10_000, quiet_minutes=0))
    for job in jobs:
        ingest_queue.mark_group_extracted(job["ids"], 1, 0)
    return [job["text"] for job in jobs]


@pytest.fixture
def original(kb) -> list[dict]:
    """A session of two sentences that the KB has."""
    records = [said("The relay chatters.", 1), snapshot(), said("We add a diode.", 2)]
    assert arrives(records, ROOT, 3).id
    return records


def ledger() -> list[tuple]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT uri, last_kind, refused_rows FROM ingest_resend_events ORDER BY uri"
        ).fetchall()


# ------------------------------------------------------------------ on arrival


def test_a_piece_that_holds_only_copies_is_not_stored(original):
    done = arrives(fork(original, FORK), FORK, 10)
    assert (done.id, done.requeued) == (None, False), "answered like any repeat"
    assert ingest_queue.queue_depth() == 1
    assert ledger() == [(f"session:{FORK}#copied", "copied", 1)]


def test_the_backlog_does_not_keep_a_fork_from_its_own_text(original, monkeypatch):
    monkeypatch.setattr(ingest_queue, "MAX_PENDING", 1)
    assert arrives(fork(original, FORK), FORK, 10).id is None
    with pytest.raises(ingest_queue.QueueFull):
        arrives([said("The diode is in.", 11, FORK)], FORK, 12)


def test_one_word_of_its_own_and_the_piece_is_stored_whole(original):
    own = said("The diode is in.", 11, FORK)
    done = arrives([*fork(original, FORK), own], FORK, 12)
    with db.connect() as conn:
        row = conn.execute("SELECT content FROM ingest_queue WHERE id = %s", (done.id,)).fetchone()
    assert row[0].count("\n") == 4 and "The relay chatters." in row[0]


@pytest.mark.parametrize(
    "tail",
    [
        '{"type":"user","message":{"role":"user","content":"half of a long rec',
        jsonl([{"type": "attachment", "attachment": {"type": "queued_command"}}]),
        jsonl([{"role": "user", "content": "A record of another make."}]),
        "[1]\n",
        '{"forkedFrom":' + "[" * 200_000 + "]" * 200_000 + "}\n",
        '{"forkedFrom":' + "9" * 5_000 + "}\n",
    ],
    ids=["half", "attachment", "role", "list", "deep", "digits"],
)
def test_what_might_hold_words_is_stored(original, tail):
    assert arrives(jsonl(fork(original, FORK)) + tail, FORK, 10).id


def test_the_guard_can_be_switched_off(original, monkeypatch):
    monkeypatch.setattr(settings, "kb_ingest_resend_guard", False)
    assert arrives(fork(original, FORK), FORK, 10).id
    assert [t.count("We add a diode.") for t in night()] == [1, 1]


def test_a_copy_in_another_project_is_one_too(original):
    assert arrives(fork(original, FORK), FORK, 10, project="webapp").id is None


# ------------------------------------------------------------------ at night


def test_only_the_forks_own_words_count_towards_the_backlog(kb, monkeypatch):
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 4096)
    records = [said("A long conversation. " * 1000, 1)]
    root = arrives(records, ROOT, 3)
    ingest_queue.mark_extracted(root.id, 1, 0)
    assert arrives([*fork(records, FORK), said("One new word.", 11, FORK)], FORK, 12).id
    assert backlog.count_windows() == len(prep._assemble_jobs(ingest_queue.pending_groups())) == 1


def test_the_night_reads_only_what_the_fork_said_itself(original):
    arrives([*fork(original, FORK), snapshot(), said("The diode is in.", 11, FORK)], FORK, 12)
    assert night() == ["The relay chatters.\n\nWe add a diode.", "The diode is in."]
    seen = drainstats._COHORT_STATS["transcripts"]
    copied = seen["copied_chars"]
    assert copied == len(jsonl(fork(original, FORK)))
    assert seen["raw_chars"] + copied == len(
        jsonl([*original, *fork(original, FORK), snapshot(), said("The diode is in.", 11, FORK)])
    )


def test_words_without_a_mark_between_two_copies_are_read(original):
    """No fork has shown any so far; then they are not known from its original either."""
    first, *rest = fork(original, FORK)
    assert arrives([first, said("Nobody marked this.", 1.5, FORK), *rest], FORK, 10).id
    assert night()[1] == "Nobody marked this."


def test_a_fork_that_waited_since_before_the_rule_is_done_without_a_model(original):
    """The bookkeeping between its copies is no transcript without words."""
    records = [*original, *[snapshot(SILENT_MAX_CHARS // 2)] * 4, said("It holds.", 2.5)]
    arrives([records[-1]], ROOT, 3)
    with db.transaction() as conn:  # as such a piece was stored until now
        text = jsonl(fork(records, FORK))
        waiting = conn.execute(
            "INSERT INTO ingest_queue (project, kind, content, content_hash, meta, created_at) "
            "VALUES ('acme', 'session', %s, 'h', %s::jsonb, %s) RETURNING id",
            (text, json.dumps({"source_uri": f"session:{FORK}"}), at(10)),
        ).fetchone()[0]
    assert len(night()) == 1
    with db.connect() as conn:
        row = conn.execute("SELECT status FROM ingest_queue WHERE id = %s", (waiting,)).fetchone()
    assert row == ("extracted",)
    assert drainstats._COHORT_STATS["transcripts"]["unread_rows"] == 1
    assert digest_health_lines.health_alert_lines(dict(drainstats._COHORT_STATS)) == []


def test_text_of_a_fork_in_an_unknown_format_still_raises_the_alarm(original):
    """The words that it copied do not stand for the ones that nobody could read."""
    unknown = [{"type": "speech", "say": "x" * 1000}] * (SILENT_MAX_CHARS // 1000 + 1)
    done = arrives([*fork(original, FORK), said("", 11, FORK), *unknown], FORK, 12)
    assert len(night()) == 1
    with db.connect() as conn:
        row = conn.execute("SELECT error FROM ingest_queue WHERE id = %s", (done.id,)).fetchone()
    assert "has its format changed?" in row[0]


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"timestamp": at(5).isoformat()}, "the original sent nothing after it was written"),
        ({"timestamp": "2026-12-20T08:01:00"}, "a time without a zone"),
        ({"timestamp": None}, "no time"),
        ({"forkedFrom": {"sessionId": "who", "messageUuid": "m"}}, "an original nobody knows"),
        ({"forkedFrom": {"sessionId": FORK, "messageUuid": "m"}}, "itself"),
        ({"forkedFrom": {"messageUuid": "m"}}, "no session"),
        ({"forkedFrom": ROOT}, "another form"),
        ({"forkedFrom": None}, "none"),
    ],
)
def test_a_copy_that_the_kb_may_not_have_is_read(original, change, why):
    record = copy_of(said("The fuse is old.", 1.5), FORK) | change
    assert arrives([*fork(original, FORK), record], FORK, 10).id, why
    assert night()[1] == "The fuse is old.", why


def test_a_message_about_forks_is_no_copy(original):
    words = 'A copied record has "forkedFrom":{"sessionId":"root-1"} in it.'
    nested = said("Look at this result.", 12, FORK, toolUseResult=copy_of(original[0], FORK))
    arrives([said(words, 11, FORK), nested], FORK, 13)
    assert night()[1] == f"{words}\n\nLook at this result."


# ------------------------------------------------------------------ forks of forks


def test_a_fork_of_a_fork_that_said_nothing_itself(original):
    """The one in the middle left no row, only the note that its copy was refused."""
    middle = fork(original, FORK)
    assert arrives(middle, FORK, 10).id is None
    assert arrives(fork(middle, SECOND), SECOND, 20).id is None
    assert len(night()) == 1


def _family(rng: random.Random, flushed_first: bool) -> tuple[list[str], list[str]]:
    """Sessions that talk, fork, send and are read in any order. Gives all sentences, and all
    texts that the models got."""
    sessions, sent, sentences, read = {"s0": []}, {"s0": 0}, [], []
    clock = 0

    def send(name: str) -> None:
        waiting = sessions[name][sent[name] :]
        while waiting:
            n = rng.randint(1, len(waiting))
            arrives(waiting[:n], name, clock, project=rng.choice(["acme", "webapp"]))
            sent[name] += n
            waiting = waiting[n:]

    for _ in range(rng.randint(12, 30)):
        clock += 1
        name, what = rng.choice(list(sessions)), rng.random()
        if what < 0.5:
            sentences.append(f"Sentence {len(sentences)} ends.")
            sessions[name].append(said(sentences[-1], clock, name))
        elif what < 0.6:
            sessions[name].append(snapshot(rng.randint(1, 50)))
        elif what < 0.75 and len(sessions) < 6:
            if flushed_first:
                send(name)
            new = f"s{len(sessions)}"
            sessions[new], sent[new] = fork(sessions[name], new), 0
        elif what < 0.95:
            send(name)
        else:
            read += night()
    clock += 1
    for name in rng.sample(list(sessions), len(sessions)):
        send(name)
    return sentences, read + night()


@pytest.mark.parametrize("flushed_first", [True, False])
def test_every_sentence_is_read_and_none_twice(kb, flushed_first):
    """A session sends its text at the end of each turn, so a fork copies nothing that is not on
    its way already. If it ever does, a sentence may be read twice, but none is lost."""
    for seed in range(20):
        with db.transaction() as conn:
            conn.execute("TRUNCATE ingest_queue, ingest_resend_events CASCADE")
        sentences, read = _family(random.Random(seed), flushed_first)
        times = {s: sum(text.split("\n\n").count(s) for text in read) for s in sentences}
        assert min(times.values()) > 0, f"seed {seed} lost a sentence"
        if flushed_first:
            assert max(times.values()) == 1, f"seed {seed} read a sentence twice"


# ------------------------------------------------------------------ the report


def test_forks_raise_no_alarm_about_resends(original, monkeypatch):
    monkeypatch.setattr(settings, "kb_resend_alert_per_night", 1)
    copies = jsonl(fork(original, FORK))
    for n in range(3):
        ingest_queue.enqueue("acme", copies + jsonl([snapshot(n)]), source_uri=f"session:{FORK}")
    summary = fleet_flush.resend_summary()
    size = sum(len(copies + jsonl([snapshot(n)])) for n in range(3))
    assert summary == {"copied_sessions": 1, "copied_rows": 3, "copied_mb": round(size / 1e6, 1)}
    assert digest_fleet_lines.resend_guard_alert(summary) is None

    twin = "session:other"
    with db.transaction() as conn:
        queue_guard.record_refusal(
            conn, principal="p", uri=twin, kind="hash", project="acme", box=None,
            canonical_id=1, raw_bytes=5,
        )  # fmt: skip
    summary = fleet_flush.resend_summary()
    assert (summary["refused_rows"], summary["sessions"], summary["boxes"]) == (1, 1, ["p"])
    assert summary["copied_rows"] == 3


def test_a_text_without_forks_costs_no_look_at_the_database(monkeypatch):
    monkeypatch.setattr(session_copies, "connect", None)
    assert session_copies.own_text("no forks here\n", "session:x") == "no forks here\n"
