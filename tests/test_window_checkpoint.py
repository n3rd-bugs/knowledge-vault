"""PER-WINDOW EXTRACTION CHECKPOINTS: a multi-window group resumes where it
stopped instead of re-extracting from window 1 every night.

THE WASTE (measured 2026-08-10). A coalesced group is extracted one
context-sized window at a time and its rows flip only when the LAST window lands.
That flip is all-or-nothing on purpose — a session must never half-land in the
queue's status accounting — but it also meant the EXTRACTION CALLS had no memory.
Three giant sessions (acme 269 rows/116 MB at deferrals=6, plantdb 59/52 MB,
weird-rtos 10/8 MB) spent ~8 GPU-hours a night re-extracting windows whose items
were already stored (they dedupe to nothing on content_hash), then hit the same
failing window and deferred the whole group again. One night's report: 7.9 h of
drain, 0 rows drained, 0 items saved. The same restart waste hits any giant
interrupted by the tail reserve or the deadline.

WHAT CHANGED, AND WHAT DID NOT. Row flips are untouched: still group-atomic,
still one attempt/deferral per local day, same failure taxonomy. Only the extraction
calls remember — a window whose ``extract_and_ingest`` RETURNED has its items
durably stored (Invariant 3), so re-running it is pure waste, and the checkpoint
records which those were, by a hash of each window's text.

These tests pin: the checkpoint is persisted per window; the next pass extracts
ONLY the outstanding windows; the totals booked by ``mark_group_extracted`` are
the SUM across every pass (the ``saved_count`` truthfulness this repo already has
history with — see tests/test_saved_count.py); a window whose text or boundaries
changed is read again, while a session that only grew keeps its banked windows;
a value in another form counts as no checkpoint; the kill switch restores the old
behaviour exactly; the deferral counter still climbs; completion and
``requeue_extracted`` leave no residue; and a single-window group is never checkpointed at all.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from kbcore import ingest_queue
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import ExtractorUnavailable
from kbworker import backlog, consolidate, prep, sessions
from tests.test_program_text import _message

# Four windows, deterministic and independent of num_ctx: the SPLIT is pinned by
# tests/test_drain_windows.py, and this suite is about what the drain remembers
# ACROSS runs. The slices are fractions of the assembled text, so any change to the
# group's rows moves every boundary; ``_real_cut`` puts the drain's own splitter back.
WINDOWS = 4
_REAL_FIT = prep._fit_windows


@pytest.fixture(autouse=True)
def _four_windows(monkeypatch):
    def split(text: str) -> list[str]:
        n = max(1, len(text) // WINDOWS)
        return [text[i * n : (i + 1) * n] for i in range(WINDOWS - 1)] + [text[(WINDOWS - 1) * n :]]

    monkeypatch.setattr(prep, "_fit_windows", split)


@pytest.fixture(autouse=True)
def _no_stand_down(monkeypatch):
    """Disarm the wall-clock/power guard: a suite run after the noon deadline
    would otherwise stop these drains at a cohort boundary."""
    monkeypatch.setattr(settings, "kb_drain_deadline", "")
    monkeypatch.setattr(settings, "kb_drain_deadline_days", "")
    monkeypatch.setattr(settings, "kb_power_db", "")
    consolidate.reset_stop_cache()
    consolidate._STOP_LOG.clear()
    yield
    consolidate.reset_stop_cache()
    consolidate._STOP_LOG.clear()


@pytest.fixture(autouse=True)
def _two_nights_in_one_day(monkeypatch):
    """These tests compress 'tomorrow night' into a second ``_drive`` seconds
    later, which the per-DAY attempt budget (review #4) would otherwise skip: a
    content-failed row is not re-offered until the civil day turns. Pin the
    boundary to the future so every drive counts as a fresh day; the budget
    itself is pinned in tests/test_drain_refill.py."""
    monkeypatch.setattr(
        ingest_queue, "drain_day_start", lambda: datetime.now(UTC) + timedelta(days=1)
    )


def _enqueue(project: str, body: str, source_uri: str | None = None) -> int:
    res = ingest_queue.enqueue(project, body, kind="session", source_uri=source_uri)
    assert res.id is not None, "setup failed to queue the row"
    return res.id


def _age(ids: list[int], minutes: int = 120) -> None:
    """Backdate rows past the coalescing quiet window (a group of 2+ rows is only
    returned once it has been quiet, so a test of a grown session needs this)."""
    with transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET created_at = now() - make_interval(mins => %s) "
            "WHERE id = ANY(%s)",
            (minutes, list(ids)),
        )


def _row(qid: int) -> tuple[str, int, int, int, int]:
    with connect() as conn:
        return conn.execute(
            "SELECT status, attempts, deferrals, coalesce(saved_count, 0), "
            "coalesce(rejected_count, 0) FROM ingest_queue WHERE id = %s",
            (qid,),
        ).fetchone()


def _checkpoint(qid: int) -> dict | None:
    with connect() as conn:
        meta = conn.execute("SELECT meta FROM ingest_queue WHERE id = %s", (qid,)).fetchone()[0]
    return ingest_queue.window_checkpoint(meta or {})


class _Extractor:
    """A call-recording ``extract_and_ingest``: records the text of every window
    it is asked to extract, yields a per-window (saved, rejected), and can raise
    for one window index. The recording IS the assertion — the whole feature is
    about which extraction calls do NOT happen."""

    def __init__(self, yields: dict[int, tuple[int, int]], fail_at: int | None = None, exc=None):
        self.seen: list[str] = []
        self.yields = yields
        self.fail_at = fail_at
        self.exc = exc

    def __call__(self, text, project, uri, **kw):
        idx = kw["extra_detail"].get("window", 0)
        self.seen.append(text)
        if self.fail_at is not None and idx == self.fail_at:
            raise self.exc
        return self.yields.get(idx, (1, 0))


def _drive(monkeypatch, extractor: _Extractor) -> tuple[int, int]:
    monkeypatch.setattr(sessions, "extract_and_ingest", extractor)
    return consolidate._drain_ingest_queue()


def _hashes(windows: list[str]) -> list[str]:
    return [ingest_queue.window_hash(w) for w in windows]


def _big(project: str, uri: str | None = None) -> tuple[int, list[str]]:
    """One queued row whose assembled text splits into :data:`WINDOWS` windows,
    plus the window texts in order (so a recorded call can be named)."""
    body = "".join(f"User: q{i}\nAssistant: a{i}\n" for i in range(120))
    qid = _enqueue(project, body, source_uri=uri)
    return qid, prep._fit_windows(body.strip())


# --------------------------------------------------------------- resume


def test_a_group_that_fails_at_window_2_banks_the_windows_that_landed(kb, monkeypatch):
    """The headline: an interrupted group writes down what it finished."""
    qid, wins = _big("cp-bank")
    ext = _Extractor({}, fail_at=2, exc=RuntimeError("the disk is full"))
    _drive(monkeypatch, ext)

    assert ext.seen == wins[:3], "the drain did not stop at the failing window"
    cp = _checkpoint(qid)
    assert cp is not None, "an interrupted group left no checkpoint — the whole feature"
    assert cp.pop("at"), "the figures count an unfinished session by this time"
    assert cp == {
        "v": 2,
        "done": _hashes(wins[:2]),
        "saved": 2,
        "rejected": 0,
        "upto_id": qid,
    }, f"the banked windows are wrong: {cp}"
    assert _row(qid)[0] == "failed", "the failure taxonomy changed"


def test_a_window_geometry_change_discards_the_checkpoint_wholesale(kb, monkeypatch):
    """The reviewed-out CRITICAL: hashing the pre-split TEXT kept the fingerprint
    valid across a num_ctx change that MOVED every window boundary — stale done
    indices then skipped content never extracted on any night, and the group
    flipped 'extracted' with knowledge silently missing. A window is known by its own
    text: same session, different split => other hashes => full re-extract."""
    qid, wins = _big("cp-geometry")
    first = _Extractor({}, fail_at=2, exc=RuntimeError("the disk is full"))
    _drive(monkeypatch, first)
    assert _checkpoint(qid)["done"] == _hashes(wins[:2])

    # Same text, DIFFERENT geometry — as a num_ctx change would produce: re-split
    # the assembled text into half as many, twice-as-large windows.
    real_fit = prep._fit_windows

    def _coarser(text: str) -> list[str]:
        fine = real_fit(text)
        return ["".join(fine[i : i + 2]) for i in range(0, len(fine), 2)]

    monkeypatch.setattr(prep, "_fit_windows", _coarser)
    second = _Extractor({})
    drained, _ = _drive(monkeypatch, second)

    # The only assertion that matters: EVERY new-geometry window was extracted;
    # nothing was skipped on the strength of the stale checkpoint.
    assert len(second.seen) == 2, "a window of the new cut was skipped"
    assert "".join(second.seen) == "".join(wins)
    assert (drained, _row(qid)[0]) == (1, "extracted")
    assert consolidate._COHORT_STATS.get("cohort_windows_resumed", 0) == 0, (
        "a stale-geometry checkpoint was honored — the exact reviewed-out knowledge-loss bug"
    )


def test_a_checkpoint_in_another_form_counts_as_none(kb):
    """One bad entry voids everything: a filtered rest could skip a window on the word of
    a value nobody wrote that way. The form with window indices is void too."""
    wins = ["a", "b", "c", "d"]
    good = {"v": 2, "done": _hashes(["a", "b"]), "saved": 1, "rejected": 0, "upto_id": 7}
    none = (set(), 0, 0, 0)
    assert ingest_queue.resume_windows({"extract_checkpoint": good}, wins) == ({0, 1}, 1, 0, 0)
    old = {"fp": "f" * 64, "done": [0, 1], "saved": 1, "rejected": 0, "upto_id": 7}
    h = good["done"][0]
    bad = [
        old,
        {**good, "v": 3},
        {**good, "v": "2"},
        {**good, "done": [0, 1]},
        {**good, "done": [h, True]},
        {**good, "done": [h, None]},
        {**good, "done": [h, [h]]},
        {**good, "done": [h, h[:15]]},
        {**good, "done": h},
        {**good, "done": {h: 1}},
        {"v": 2},
        [good],
        "done",
        None,
    ]
    for value in bad:
        meta = {"extract_checkpoint": value}
        assert ingest_queue.window_checkpoint(meta) is None, value
        assert ingest_queue.resume_windows(meta, wins) == none, value
        group = {"rows": [{"id": 7, "meta": meta}, {"id": 8, "meta": {}}], "overdue": True}
        assert ingest_queue.pinned_rows(group) == group["rows"], value
    for meta in (None, [], "x", 3):
        assert ingest_queue.resume_windows(meta, wins) == none
    totals = {**good, "saved": "many", "rejected": None}
    assert ingest_queue.resume_windows({"extract_checkpoint": totals}, wins)[1:3] == (0, 0)


def test_a_group_with_an_old_checkpoint_is_read_in_full(kb, monkeypatch):
    """The first night after the form changed: read again, never failed."""
    qid, wins = _big("cp-old")
    with transaction() as conn:
        conn.execute(
            "UPDATE ingest_queue SET meta = coalesce(meta, '{}'::jsonb) || %s::jsonb WHERE id = %s",
            (
                '{"extract_checkpoint": {"fp": "ab", "done": [0, 1], "saved": 9, "rejected": 9}}',
                qid,
            ),
        )
    ext = _Extractor({})
    _drive(monkeypatch, ext)

    assert ext.seen == wins
    assert _row(qid) == ("extracted", 0, 0, WINDOWS, 0)


def test_every_window_banked_counts_as_no_checkpoint(kb):
    """A group without jobs would never flip its rows."""
    wins = ["a", "b", "a"]
    meta = {"extract_checkpoint": {"v": 2, "done": _hashes(wins), "saved": 3, "rejected": 0}}
    assert ingest_queue.resume_windows(meta, wins) == (set(), 0, 0, 0)
    # The two equal windows are both done by one hash, and then nothing is left either.
    meta["extract_checkpoint"]["done"] = _hashes(["a", "b"])
    assert ingest_queue.resume_windows(meta, wins) == (set(), 0, 0, 0)


def test_windows_with_the_same_text_are_counted_one_by_one(kb, monkeypatch):
    """Windows 0 and 2 are the same text. What is left must reach zero with the last
    window that is read, and the length of ``done`` is the number of windows done."""
    a, b, c, d = "User: same\n", "User: b\n", "User: c\n", "User: d\n"
    monkeypatch.setattr(prep, "_fit_windows", lambda text: [a, b, a, c, d])
    qid = _enqueue("cp-twins", a + b + a + c + d)
    first = _Extractor({}, fail_at=1, exc=ExtractorUnavailable("down"))
    _drive(monkeypatch, first)
    assert first.seen == [a, b]
    assert _checkpoint(qid)["done"] == _hashes([a])

    second = _Extractor({}, fail_at=4, exc=ExtractorUnavailable("down"))
    _drive(monkeypatch, second)
    assert second.seen == [b, c, d], "window 2 has a banked text"
    assert sorted(_checkpoint(qid)["done"]) == sorted(_hashes([a, a, b, c]))
    assert _row(qid)[0] == "pending", "the group flipped with a window left"

    third = _Extractor({})
    assert _drive(monkeypatch, third)[0] == 1
    assert third.seen == [d]
    assert _row(qid)[0] == "extracted"


def test_a_quiet_session_that_grew_reads_only_what_is_new(kb, monkeypatch, caplog):
    """One hash over the whole group threw every banked window away as soon as a session
    gained a row and was quiet at the next start: up to a night of reading, repeated."""
    monkeypatch.setattr(prep, "_fit_windows", _REAL_FIT)
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 4096)  # small windows, a small test
    uri = "session:grown"
    body = "".join(f"User: question {i}\nAssistant: answer {i}\n" for i in range(400))
    first_id = _enqueue("cp-grown", body, uri)
    _age([first_id])
    wins = _REAL_FIT(body.strip())
    assert len(wins) > 4, "setup: too few windows"
    last = len(wins) - 1
    _drive(monkeypatch, _Extractor({}, fail_at=last, exc=ExtractorUnavailable("down")))
    assert _checkpoint(first_id)["done"] == _hashes(wins[:last])

    # Night 2: a quiet session with one more row, cut off again at its last window.
    text = body
    ids = [first_id]
    for night in (2, 3):
        more = "".join(f"User: night {night} {i}\nAssistant: ok\n" for i in range(200))
        text += more
        ids.append(_enqueue("cp-grown", more, uri))
        _age(ids)
        grown = _REAL_FIT(text.strip())
        fail = len(grown) - 1 if night == 2 else None
        ext = _Extractor({}, fail_at=fail, exc=ExtractorUnavailable("down"))
        caplog.clear()
        _drive(monkeypatch, ext)
        assert ext.seen == grown[last:], f"night {night} read a banked window again"
        assert consolidate._COHORT_STATS["cohort_windows_resumed"] == last
        resumed = [r.getMessage() for r in caplog.records if "resuming group" in r.getMessage()]
        assert len(resumed) == 1 and f"{last} of {len(grown)} window(s)" in resumed[0]
        last = len(grown) - 1
    assert {_row(i)[0] for i in ids} == {"extracted"}
    assert _row(first_id)[3] == len(grown), "the totals of the three nights do not add up"


def _with_program_text(turns: range) -> str:
    """A transcript in which every second message has the program's own sentences around it."""
    said = [_message(f"Is the pump {i} ready?") if i % 2 else f"Pump {i}" for i in turns]
    return "".join(
        json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
        for text in said
    )


@pytest.mark.parametrize("checkpoints", [True, False])
def test_counting_a_half_read_session_changes_no_row_or_statistic(
    kb, monkeypatch, checkpoints, caplog
):
    monkeypatch.setattr(settings, "kb_drain_window_checkpoint", checkpoints)
    monkeypatch.setattr(settings, "kb_program_text", False)
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 4096)
    monkeypatch.setattr(prep, "_fit_windows", _REAL_FIT)
    text = _with_program_text(range(600))
    qid = _enqueue("acme", text, "session:half")
    windows = _REAL_FIT(sessions.assemble_text(text, transcript=True, cut=True))
    assert len(windows) > 2
    ingest_queue.save_window_checkpoint(
        qid, done=_hashes(windows[:2]), saved=3, rejected=1, cut=True
    )
    _enqueue("acme", '{"type":"file-history-snapshot"}', "session:empty")

    def rows():
        with connect() as conn:
            return conn.execute("SELECT * FROM ingest_queue ORDER BY id").fetchall()

    before, stats = rows(), deepcopy(consolidate._COHORT_STATS)
    caplog.clear()
    waiting = backlog.count_windows()
    assert rows() == before and consolidate._COHORT_STATS == stats
    assert not caplog.records
    jobs = prep._assemble_jobs(ingest_queue.pending_groups())
    assert waiting == len(jobs)
    if checkpoints:
        assert waiting == len(windows) - 2


@pytest.mark.parametrize("before", [True, False])
def test_a_session_that_was_half_read_stays_in_the_form_it_was_begun_in(kb, monkeypatch, before):
    """KB_PROGRAM_TEXT changes the text of nearly every window, and a finished one is known by
    its text: the first night after the switch would read a long session again. One that is
    begun after the switch is read in the new form."""
    monkeypatch.setattr(prep, "_fit_windows", _REAL_FIT)
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 4096)  # small windows, a small test
    monkeypatch.setattr(settings, "kb_program_text", before)
    uri, body = "session:switched", _with_program_text(range(600))
    first_id = _enqueue("cp-switch", body, uri)
    _age([first_id])
    begun = _REAL_FIT(sessions.assemble_text(body, transcript=True))
    assert len(begun) > 3, "setup: too few windows"
    _drive(monkeypatch, _Extractor({}, fail_at=2, exc=ExtractorUnavailable("down")))
    assert _checkpoint(first_id)["done"] == _hashes(begun[:2])
    assert ("cut" in _checkpoint(first_id)) is before, "without the setting nothing is added"

    monkeypatch.setattr(settings, "kb_program_text", not before)
    _drive(monkeypatch, _Extractor({}, fail_at=3, exc=ExtractorUnavailable("down")))
    assert _checkpoint(first_id)["done"] == _hashes(begun[:3]), "one more night, the same form"
    more = _with_program_text(range(600, 700))
    _age([_enqueue("cp-switch", more, uri)])
    whole = sessions.assemble_text(body + more, transcript=True, cut=before)
    rest = _Extractor({})
    assert _drive(monkeypatch, rest)[0] == 2
    assert rest.seen == _REAL_FIT(whole)[3:], "a finished window was read again"

    body = _with_program_text(range(1000, 1200))
    _enqueue("cp-switch", body, "session:begun-later")
    later = _Extractor({})
    _drive(monkeypatch, later)
    assert later.seen == _REAL_FIT(sessions.assemble_text(body, transcript=True, cut=not before))


def test_a_banked_window_that_matches_nothing_is_reported_and_dropped(kb, monkeypatch, caplog):
    """A discarded window costs GPU time again, and nothing used to say so."""
    qid, wins = _big("cp-stale")
    gone = ingest_queue.window_hash("a window of another cut")
    ingest_queue.save_window_checkpoint(
        qid, done=[gone, *_hashes(wins[:1])], saved=4, rejected=1, upto_id=qid
    )
    _drive(monkeypatch, _Extractor({}, fail_at=2, exc=ExtractorUnavailable("down")))

    assert "1 of 4 window(s) already extracted" in caplog.text
    assert "1 banked window(s) match no text any more" in caplog.text
    assert _checkpoint(qid)["done"] == _hashes(wins[:2])


def test_the_next_pass_extracts_ONLY_the_outstanding_windows(kb, monkeypatch):
    """~8 GPU-hours a night was windows 0..n-1 being re-mined into duplicates
    that dedupe to nothing. The second pass must call the extractor for 2 and 3
    and for nothing else."""
    qid, wins = _big("cp-resume")
    first = _Extractor({}, fail_at=2, exc=RuntimeError("the disk is full"))
    _drive(monkeypatch, first)
    assert first.seen == wins[:3]

    second = _Extractor({})
    drained, _saved = _drive(monkeypatch, second)

    assert second.seen == wins[2:], (
        f"the resumed pass re-extracted stored windows: {len(second.seen)} calls, expected 2"
    )
    assert (drained, _row(qid)[0]) == (1, "extracted"), "the resumed group did not finish"
    assert consolidate._COHORT_STATS["cohort_windows_resumed"] == 2, "resume is invisible"
    assert consolidate._COHORT_STATS["cohort_groups_resumed"] == 1


def test_the_totals_are_the_SUM_across_both_passes(kb, monkeypatch):
    """saved_count TRUTHFULNESS across nights (tests/test_saved_count.py owns the
    within-run half). A group finished over two runs must book what it actually
    produced — restoring the checkpointed totals is the only way, because the
    windows that produced them are never re-run."""
    qid, _wins = _big("cp-totals")
    first = _Extractor({0: (2, 1), 1: (3, 0)}, fail_at=2, exc=RuntimeError("the disk is full"))
    _drive(monkeypatch, first)

    second = _Extractor({2: (5, 2), 3: (7, 1)})
    _drained, saved_this_run = _drive(monkeypatch, second)

    status, _a, _d, saved, rejected = _row(qid)
    assert (status, saved, rejected) == ("extracted", 2 + 3 + 5 + 7, 1 + 0 + 2 + 1), (
        "the group booked only the last run's yield"
    )
    assert saved_this_run == 5 + 7, (
        "restored totals leaked into THIS run's queued_items_saved — the run report "
        "would claim credit for items saved on an earlier night"
    )


def test_the_checkpoint_advances_window_by_window_not_once_at_the_end(kb, monkeypatch):
    """Persisting at the end would checkpoint only the groups that never needed
    one. Each landed window must be visible to the NEXT run immediately."""
    qid, wins = _big("cp-incremental")
    seen_states: list[list[str]] = []

    class _Watching(_Extractor):
        def __call__(self, text, project, uri, **kw):
            cp = _checkpoint(qid)
            seen_states.append(list(cp["done"]) if cp else [])
            return super().__call__(text, project, uri, **kw)

    _drive(monkeypatch, _Watching({}, fail_at=3, exc=RuntimeError("the disk is full")))

    assert seen_states == [_hashes(wins[:n]) for n in range(4)], (
        f"the checkpoint did not advance window by window: {seen_states}"
    )
    assert _checkpoint(qid)["done"] == _hashes(wins[:3])


# ------------------------------------------------------------ the text guard


def test_a_group_whose_TEXT_CHANGED_discards_the_checkpoint_and_re_extracts_all(kb, monkeypatch):
    """THE safety property. A late chunk coalesces into the group and (with this
    file's splitter) every boundary MOVES, so no window has a banked text any more.
    Full re-extraction is the correct answer, and Invariant 3 makes it harmless."""
    uri = "session:drifting"
    body = "".join(f"User: q{i}\nAssistant: a{i}\n" for i in range(120))
    first_id = _enqueue("cp-drift", body, uri)
    _age([first_id])
    first = _Extractor({}, fail_at=2, exc=RuntimeError("the disk is full"))
    _drive(monkeypatch, first)
    assert len(_checkpoint(first_id)["done"]) == 2, "setup: no checkpoint to invalidate"

    late = _enqueue("cp-drift", "User: one more thing\nAssistant: noted\n", uri)
    _age([first_id, late])

    second = _Extractor({})
    _drive(monkeypatch, second)

    assert len(second.seen) == WINDOWS, (
        f"a moved window was skipped on a stale checkpoint: {len(second.seen)} calls"
    )
    assert consolidate._COHORT_STATS["cohort_windows_resumed"] == 0, (
        "a stale checkpoint was trusted"
    )
    assert _row(first_id)[0] == "extracted" and _row(late)[0] == "extracted"


# ------------------------------------------------------------- kill switch


@pytest.mark.parametrize("checkpoints", [True, False])
def test_without_checkpoints_the_setting_says_in_what_form_a_session_is_read(
    monkeypatch, checkpoints
):
    monkeypatch.setattr(settings, "kb_drain_window_checkpoint", checkpoints)
    monkeypatch.setattr(settings, "kb_program_text", True)
    begun = {"v": 2, "done": _hashes(["a"]), "saved": 1, "rejected": 0}
    assert prep._without_program_text({"extract_checkpoint": begun}) is not checkpoints


def test_the_kill_switch_restores_the_old_full_re_extract_behaviour(kb, monkeypatch):
    """kb_drain_window_checkpoint=False must be today's behaviour exactly: no
    checkpoint written, and the next pass starts again at window 0."""
    monkeypatch.setattr(settings, "kb_drain_window_checkpoint", False)
    qid, wins = _big("cp-off")

    first = _Extractor({}, fail_at=2, exc=RuntimeError("the disk is full"))
    _drive(monkeypatch, first)
    assert first.seen == wins[:3]
    assert _checkpoint(qid) is None, "the kill switch still wrote a checkpoint"

    second = _Extractor({})
    _drive(monkeypatch, second)
    assert second.seen == wins, "the old behaviour is not a full re-extraction"
    assert consolidate._COHORT_STATS["cohort_windows_resumed"] == 0


# ------------------------------------------- failure paths are UNCHANGED


def test_the_deferral_counter_still_climbs_on_the_same_failing_window(kb, monkeypatch):
    """Escalation via DEFERRAL_CAP is untouched — a poisonous window still
    escalates, it just gets there without re-extracting the good windows first.
    One run per LOCAL day here: the burn is bounded per day (review #5 pipe-2),
    so a same-day boot catch-up no longer advances the counter."""
    qid, wins = _big("cp-defer")

    for run in (1, 2, 3):
        monkeypatch.setattr(ingest_queue, "drain_day_start", lambda run=run: datetime(2026, 1, run))
        ext = _Extractor({}, fail_at=2, exc=ExtractorUnavailable("ollama restarting"))
        _drive(monkeypatch, ext)
        status, attempts, deferrals, _s, _r = _row(qid)
        assert (status, attempts, deferrals) == ("pending", 0, run), (
            f"run {run}: an outage must defer once per day and burn no attempt"
        )
        expected = wins[:3] if run == 1 else wins[2:3]
        assert ext.seen == expected, (
            f"run {run}: extracted {len(ext.seen)} window(s), wanted {len(expected)}"
        )


def test_a_deferred_group_resumes_at_the_failing_window_and_can_still_finish(kb, monkeypatch):
    """The outage heals: the group picks up at the window that failed, not at 0."""
    qid, wins = _big("cp-heal")
    _drive(monkeypatch, _Extractor({}, fail_at=1, exc=ExtractorUnavailable("down")))

    healed = _Extractor({})
    _drive(monkeypatch, healed)

    assert healed.seen == wins[1:], "the healed run re-extracted the window that landed"
    assert _row(qid)[0] == "extracted"


def test_a_group_stopped_by_the_DEADLINE_resumes_at_its_next_window(kb, monkeypatch):
    """The other half of the motivation. A giant is interrupted by the tail
    reserve or the wall-clock cutoff far more often than by a bad window: the
    drain stops BETWEEN cohorts, which since windowing can land mid-GROUP, and
    the rows are simply left 'pending'. That path must resume too — otherwise the
    biggest sessions, the ones that cannot finish inside one window, are exactly
    the ones that never make progress."""
    monkeypatch.setattr(settings, "kb_extract_ensemble", "qwen3:14b")
    monkeypatch.setattr(settings, "kb_ensemble_shadow", False)  # live ⇒ real cohorts
    monkeypatch.setattr(settings, "kb_drain_cohort", 2)  # two windows per cohort
    monkeypatch.setattr(consolidate, "_cohort_prepare", lambda batch: ({}, {}))
    qid, wins = _big("cp-deadline")

    first = _Extractor({})
    monkeypatch.setattr(consolidate, "should_stop", lambda: "deadline" if first.seen else None)
    _drive(monkeypatch, first)

    assert first.seen == wins[:2], "the drain did not stop at the cohort boundary"
    assert _row(qid)[0] == "pending", "an interrupted group must stay pending, never lost"
    assert _checkpoint(qid)["done"] == _hashes(wins[:2]), "the landed windows were not banked"

    monkeypatch.setattr(consolidate, "should_stop", lambda: None)
    second = _Extractor({})
    _drive(monkeypatch, second)

    assert second.seen == wins[2:], "the next night restarted the giant from window 0"
    assert _row(qid)[0] == "extracted"


# ------------------------------- only nights without a step forward count


def _count(qid: int, **columns: int) -> None:
    with transaction() as conn:
        for name in columns:
            assert name in ("attempts", "deferrals")
            conn.execute(
                f"UPDATE ingest_queue SET {name} = %s WHERE id = %s",  # noqa: S608
                (columns[name], qid),
            )


def _bad_at(window: int) -> _Extractor:
    """An error that says nothing about the text, so it ends the session for tonight. A window
    that no model can read does not (tests/test_drain_windows.py)."""
    return _Extractor({}, fail_at=window, exc=RuntimeError("the disk is full"))


def test_one_error_a_night_never_gives_up_a_session(kb, monkeypatch):
    """Every night another text meets an error, and every text is read at the next try. The
    three nights were counted together, and the third one ended the session."""
    qid, wins = _big("cp-flaky")
    for bad in (1, 2, 3):
        ext = _bad_at(bad)
        _drive(monkeypatch, ext)
        assert ext.seen[-2:] == wins[bad - 1 : bad + 1], "one text further than last night"
        assert _row(qid)[:2] == ("failed", 1), "a night that got further is counted alone"
    last = _Extractor({})
    _drive(monkeypatch, last)
    assert last.seen == wins[3:]
    assert _row(qid)[0] == "extracted"


def test_an_error_that_comes_every_night_ends_the_session_and_names_it(kb, monkeypatch):
    """Everything before that text is banked, so from the second night on it is the first."""
    from kbworker import tail_steps

    qid, wins = _big("cp-poison", uri="session:long")
    _drive(monkeypatch, _bad_at(0))  # one error before anything was read
    for night in (1, 2, 3):
        ext = _bad_at(2)
        _drive(monkeypatch, ext)
        assert ext.seen == (wins[:3] if night == 1 else wins[2:3])
        assert _row(qid)[:2] == ("failed", night)
    lines = tail_steps.digest_lines(dict(consolidate._COHORT_STATS))
    assert "drain: 1 group(s) retired at attempts cap: cp-poison::session:long" in lines

    after = _Extractor({})
    _drive(monkeypatch, after)
    assert after.seen == [], "a session that was given up is not offered again"


def test_a_step_forward_counts_for_every_row_and_reopens_none(kb, monkeypatch):
    """The rows of a session join on different nights. One that was given up is not read with
    the others, so it stays given up."""
    gone = _enqueue("cp-rows", "User: an older piece\nAssistant: y", source_uri="session:rows")
    ingest_queue.escalate_rows([gone], "unparseable")
    first, _wins = _big("cp-rows", uri="session:rows")
    second = _enqueue("cp-rows", "User: joined later\nAssistant: x", source_uri="session:rows")
    _count(first, attempts=2)
    _count(second, attempts=1)
    _age([gone, first, second])

    _drive(monkeypatch, _bad_at(1))

    assert _row(first)[:2] == _row(second)[:2] == ("failed", 1)
    assert _row(gone)[:2] == ("failed", ingest_queue.MAX_ATTEMPTS)
    everything = [gone, first, second]  # as if it had been given up while the pass was reading
    ingest_queue.save_window_checkpoint(first, done=[], saved=0, rejected=0, ids=everything)
    assert _row(first)[:2] == _row(second)[:2] == ("pending", 0), "one group for any later run"
    assert _row(gone)[:2] == ("failed", ingest_queue.MAX_ATTEMPTS)


def test_a_pass_that_ends_after_a_step_forward_leaves_the_session_on_offer(kb, monkeypatch):
    """Also to a second run of the same day, which leaves out what failed today."""
    monkeypatch.setattr(settings, "kb_extract_ensemble", "qwen3:14b")
    monkeypatch.setattr(settings, "kb_ensemble_shadow", False)
    monkeypatch.setattr(settings, "kb_drain_cohort", 2)  # two windows per cohort
    monkeypatch.setattr(consolidate, "_cohort_prepare", lambda batch: ({}, {}))
    qid, wins = _big("cp-cut")
    _drive(monkeypatch, _bad_at(1))

    cut = _Extractor({})
    monkeypatch.setattr(consolidate, "should_stop", lambda: "deadline" if cut.seen else None)
    _drive(monkeypatch, cut)
    assert cut.seen == wins[1:3]
    assert _row(qid)[:2] == ("pending", 0)

    monkeypatch.setattr(consolidate, "should_stop", lambda: None)
    rest = _Extractor({})
    _drive(monkeypatch, rest)
    assert rest.seen == wins[3:]
    assert _row(qid)[0] == "extracted"


def test_an_outage_after_a_step_forward_does_not_use_up_the_deferrals(kb, monkeypatch):
    """The same for a model that goes away every night after some texts."""
    qid, _wins = _big("cp-outages")
    _count(qid, deferrals=ingest_queue.DEFERRAL_CAP - 1)
    _drive(monkeypatch, _Extractor({}, fail_at=1, exc=ExtractorUnavailable("down")))
    assert _row(qid)[:3] == ("pending", 0, 1)


def test_without_checkpoints_three_failed_nights_end_the_session_as_before(kb, monkeypatch):
    """Then nothing is banked and every night begins at the first text: none is a step forward."""
    monkeypatch.setattr(settings, "kb_drain_window_checkpoint", False)
    qid, _wins = _big("cp-no-memory")
    for night, bad in enumerate((1, 2, 3), start=1):
        _drive(monkeypatch, _bad_at(bad))
        assert _row(qid)[:2] == ("failed", night)


# ----------------------------------------------------------- no residue


def test_a_completed_group_leaves_no_checkpoint_behind(kb, monkeypatch):
    """Cleared in the same transaction as the flip: a finished group must not
    carry resume state that a future re-open could read."""
    qid, _wins = _big("cp-clean")
    _drive(monkeypatch, _Extractor({}))

    assert _row(qid)[0] == "extracted"
    assert _checkpoint(qid) is None, "a completed group left checkpoint residue"


def test_requeue_extracted_clears_the_checkpoint(kb):
    """A group an owner deliberately re-opens starts FRESH. (Completion already
    strips the key, so this pins the belt-and-braces clear for any row that
    reached 'extracted' by another path.)"""
    qid = _enqueue("cp-requeue", "produced nothing at all")
    ingest_queue.save_window_checkpoint(qid, done=_hashes(["a", "b"]), saved=0, rejected=0)
    ingest_queue.mark_extracted(qid, saved=0, rejected=0)
    assert _checkpoint(qid) is not None, "setup: no checkpoint to clear"

    assert ingest_queue.requeue_extracted(project="cp-requeue", reason="test") == [qid]
    assert _checkpoint(qid) is None, "a re-opened group would resume past its own re-mining"
    assert _row(qid)[0] == "pending"


def test_the_checkpoint_write_never_touches_the_rest_of_meta(kb):
    """meta carries the grouping key. A checkpoint that clobbered source_uri would
    scatter a session across as many groups as it has rows."""
    qid = _enqueue("cp-meta", "a session row", source_uri="session:keep-me")
    ingest_queue.save_window_checkpoint(qid, done=_hashes(["a"]), saved=1, rejected=0)

    with connect() as conn:
        meta = conn.execute("SELECT meta FROM ingest_queue WHERE id = %s", (qid,)).fetchone()[0]
    assert meta["source_uri"] == "session:keep-me", "the checkpoint overwrote the grouping key"
    assert meta["extract_checkpoint"]["done"] == _hashes(["a"])


# --------------------------------------------------- pointless churn guard


def test_a_SINGLE_window_group_is_never_checkpointed(kb, monkeypatch):
    """One UPDATE per drained note, for a group that can never resume, is pure
    churn — and the queue is mostly small notes."""
    calls: list[int] = []
    monkeypatch.setattr(
        ingest_queue,
        "save_window_checkpoint",
        lambda qid, **kw: calls.append(qid),
    )
    monkeypatch.setattr(prep, "_fit_windows", lambda text: [text])  # one window, really
    qid = _enqueue("cp-single", "User: a small note\nAssistant: noted")

    _drive(monkeypatch, _Extractor({}))

    assert calls == [], "a single-window group wrote a checkpoint"
    assert _row(qid)[0] == "extracted"


def test_a_multi_window_group_DOES_reach_the_store(kb, monkeypatch):
    """The other half of the churn guard: the spy above must be able to fail."""
    calls: list[int] = []
    real = ingest_queue.save_window_checkpoint
    monkeypatch.setattr(
        ingest_queue,
        "save_window_checkpoint",
        lambda qid, **kw: (calls.append(qid), real(qid, **kw))[1],
    )
    qid, _wins = _big("cp-multi")

    _drive(monkeypatch, _Extractor({}))

    assert calls == [qid] * (WINDOWS - 1), (
        f"expected one checkpoint per landed window bar the last, got {len(calls)}"
    )


# ------------------------------------------------ the re-arm keeps the memory


def test_an_identical_resubmission_over_a_terminal_row_keeps_the_checkpoint(kb):
    """Review #4 P2: enqueue's ON CONFLICT re-arm set meta = EXCLUDED.meta,
    wiping extract_checkpoint on IDENTICAL resubmission — the one case where the
    banked windows are MOST likely to still match. queue_repair.requeue_failed
    preserves it for the same reason; the re-arm now merges it forward."""
    body = "".join(f"User: q{i}\nAssistant: a{i}\n" for i in range(120))
    qid = _enqueue("cp-rearm", body)
    with transaction() as conn:  # terminally failed: the re-arm's WHERE clause
        conn.execute(
            "UPDATE ingest_queue SET status = 'failed', attempts = %s WHERE id = %s",
            (ingest_queue.MAX_ATTEMPTS, qid),
        )
    ingest_queue.save_window_checkpoint(qid, done=_hashes(["a", "b"]), saved=2, rejected=1)
    banked = _checkpoint(qid)
    assert banked is not None, "setup failed to bank a checkpoint"

    res = ingest_queue.enqueue("cp-rearm", body, kind="session")
    assert (res.id, res.requeued) == (qid, True), "setup did not re-arm the terminal row"

    assert _checkpoint(qid) == banked, "the re-arm merge clobbered the banked checkpoint"
    with connect() as conn:
        meta = conn.execute("SELECT meta FROM ingest_queue WHERE id = %s", (qid,)).fetchone()[0]
    assert meta.get("submitted_by"), "the rest of meta must still be the FRESH submission's"


def test_a_fresh_enqueue_carries_no_checkpoint_residue(kb):
    """The preserve-slice collapses to '{}' when there is nothing to preserve —
    a brand-new row must not grow an extract_checkpoint key."""
    qid = _enqueue("cp-fresh", "User: new\nAssistant: row")
    assert _checkpoint(qid) is None
