"""The morning line about a note that recall shows again and again (kbcore.recall_count).

Real DB in kb_test; only the push channel is replaced.
"""

from __future__ import annotations

import pytest

from kbcore import db, items, notify, recall, recall_count, search_misses, search_rank
from kbcore.config import settings
from kbcore.ingest import ingest
from kbworker import digest, run_report

pytestmark = pytest.mark.usefixtures("kb")

TITLE = "Pump table"


@pytest.fixture(autouse=True)
def _switched_on(monkeypatch):
    monkeypatch.setattr(settings, "kb_program_text", True)
    monkeypatch.setattr(settings, "kb_weekly_report", False)
    monkeypatch.setattr(settings, "kb_disk_alert_pct", 80)


@pytest.fixture()
def push(monkeypatch):
    """Pushes the morning message of a night with a full disk: its lines, title and priority."""
    sent: list[tuple] = []

    def record(lines, title="KB nightly", priority="default", **_kw):
        sent.append((lines, title, priority))
        return True

    monkeypatch.setattr(notify, "push_until_sent", record)

    def run() -> tuple[list[str], str, str]:
        assert digest.push_run_digest({"queued_drained": 1, "disk_pct": 91.0})
        return sent[-1]

    return run


def _shown(*lines: int, tool: str = recall.TOOL, days_ago: int = 0) -> list[int]:
    """One note for each number, with so many lines in the log."""
    notes = [ingest("acme", "note", f"{TITLE} {n} {tool}", f"Row {n}.") for n in range(len(lines))]
    with db.transaction() as conn:
        for note, count in zip(notes, lines, strict=True):
            conn.execute(
                "INSERT INTO access_log (item_id, tool, query, ts) SELECT %s, %s, 'pumps', "
                "now() - make_interval(days => %s) FROM generate_series(1, %s)",
                (note, tool, days_ago, count),
            )
    return notes


def test_the_note_with_the_most_lines_of_the_last_days_is_counted():
    assert recall_count.most_shown() is None
    first, second, _third = _shown(30, 40, 30)
    _shown(500, tool="rest.search")
    _shown(500, tool=recall.TOOL + search_rank.COLLAPSE_PARITY_SUFFIX)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO access_log (item_id, tool, ts) SELECT %s, %s, now() - interval '8 days' "
            "FROM generate_series(1, 500)",
            (first, recall.TOOL),
        )
    assert recall_count.most_shown() == {"id": second, "lines": 40, "total": 100}
    assert recall_count.most_shown(days=9) == {"id": first, "lines": 530, "total": 600}


def test_the_report_has_the_counts_before_the_push(kb, monkeypatch):
    (top,) = _shown(200)
    monkeypatch.setattr(
        search_misses, "count_since", lambda days, subtype="empty": 4 if subtype == "thin" else 2
    )
    counts = {}
    report = items.get_item(run_report._write_report(counts))
    assert report.meta["search_misses_24h"] == 2
    assert report.meta["search_misses_thin_24h"] == 4
    assert report.meta["recall_top"] == {"id": top, "lines": 200, "total": 200}
    assert "search_misses" not in report.body and "recall_top" not in report.body
    monkeypatch.setattr(recall_count, "most_shown", lambda: pytest.fail("second count"))
    monkeypatch.setattr(search_misses, "count_since", lambda **kw: pytest.fail("second count"))
    digest.push_run_digest(counts)


def test_a_week_without_recall_adds_no_line_to_the_report(kb):
    report = items.get_item(run_report._write_report({}))
    assert report.meta["recall_top"] is None and "recall_top" not in report.body


def test_one_note_with_many_lines_is_named_by_its_number_after_the_disk(push):
    top, *_others = _shown(73, *[37] * 19, 36)
    lines, title, priority = push()
    line = (
        f"Needs you: note {top} is 9% of all that sessions are shown unasked. "
        f"Does it help them? kb get {top}"
    )
    assert (
        lines[:2] == ["Needs you: disk 91% full - free space before writes fail", line]
        and line.isascii()
    )
    assert TITLE not in "\n".join(lines), "a title is stored text"
    assert (title, priority) == ("KB: the night was good", "default"), "a hint raises no alarm"


@pytest.mark.parametrize(
    ("lines", "named"),
    [
        ([10] * 20, False),  # 5 % of 200
        ([11] + [10] * 19, True),
        ([100, 99], False),  # half of 199 lines, but too few to say anything
        ([100, 100], True),
        ([], False),
    ],
)
def test_the_line_needs_a_large_share_of_many_lines(push, lines, named):
    _shown(*lines)
    assert sum("shown unasked" in ln for ln in push()[0]) == int(named)


def test_a_query_that_fails_costs_only_this_line(push, monkeypatch, caplog):
    _shown(200, 200)

    def broken(days=7):
        raise RuntimeError("no such table")

    monkeypatch.setattr(recall_count, "most_shown", broken)
    lines, title, _priority = push()
    assert (lines, title) == (
        ["Needs you: disk 91% full - free space before writes fail"],
        "KB: the night was good",
    )
    assert "the share of recall is unavailable" in caplog.text


def test_without_the_setting_nothing_is_counted(push, monkeypatch):
    _shown(200, 200)
    monkeypatch.setattr(settings, "kb_program_text", False)
    monkeypatch.setattr(recall_count, "most_shown", lambda: pytest.fail("it counted"))
    assert push()[0] == ["Needs you: disk 91% full - free space before writes fail"]
