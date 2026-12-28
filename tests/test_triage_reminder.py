"""Twice a month the owner's phone says that a triage is due (PLAN.md §7.4)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kbcore import notify, review_batch, review_batch_text
from kbcore.config import settings
from kbcore.review import queue_review
from kbworker import triage_reminder
from tests.review_batch_notes import answer, carried_out, kb_review, note, shown

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def _notes(kb, monkeypatch) -> list[int]:
    """Three notes that sessions were shown, and one that none was; a batch holds three."""
    monkeypatch.setattr(settings, "kb_review_batch_max", 3)
    monkeypatch.setattr(settings, "kb_auto_apply_enabled", True)
    items = [note(f"n{i}")[0] for i in range(4)]
    for item in items[:3]:
        shown(item, times=2)
    return items


@pytest.fixture
def _phone(monkeypatch) -> list[tuple[list[str], dict]]:
    """What reaches the phone. No test may send anything to a real one."""
    sent: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(settings, "kb_notify_url", "http://127.0.0.1:9")
    monkeypatch.setattr(settings, "kb_notify_topic", "test")
    monkeypatch.setattr(
        notify, "push_until_sent", lambda lines, **how: sent.append((lines, how)) or True
    )
    return sent


def test_the_phone_says_how_much_waits_and_what_to_say(_notes, _phone):
    assert triage_reminder.main() == 0
    ((lines, how),) = _phone
    assert how == {"title": "KB: time for the triage", "unanswered": True}
    assert lines == [
        "3 notes that your sessions were shown wait for a judge. They took 100% of all places "
        "in the last 30 days.",
        'When you have tokens left, say to Claude Code on the server: "do the triage".',
    ]
    assert "".join(lines).isascii()


def test_it_names_the_conflicts_that_the_same_triage_settles(_notes, _phone):
    a, b = note("a")[0], note("b")[0]
    queue_review(a, "contradiction", {"a_id": a, "b_id": b})
    assert triage_reminder.lines()[1] == "Notes that contradict each other: 1 pair."


def test_a_short_list_is_no_reason_for_a_message(_notes, _phone, monkeypatch):
    monkeypatch.setattr(settings, "kb_review_batch_max", 4)
    assert triage_reminder.main() == 0 and not _phone, "the fourth note was never shown"
    monkeypatch.setattr(settings, "kb_review_batch_max", 0)
    assert triage_reminder.main() == 0 and not _phone, "batches are switched off"


def test_only_notes_that_a_triage_would_get_are_counted(_notes, _phone, monkeypatch):
    """Without the questions of the search test no note of this project may leave the KB. The
    phone would have called the owner to a triage that has nothing to judge."""
    monkeypatch.setattr(review_batch_text, "private_questions", lambda: None)
    for i in range(3):
        shown(note(f"own{i}", project=review_batch_text.TEST_PROJECT)[0])
    assert triage_reminder.lines()[0].startswith("3 notes ")
    monkeypatch.setattr(settings, "kb_review_batch_max", 4)
    assert not triage_reminder.lines()
    assert "Shown notes waiting: 3." in kb_review("batches")


def test_a_triage_of_last_week_needs_no_reminder(_notes, _phone):
    batch = review_batch.open_batch(1)
    assert review_batch.last_done() is None, "handed out is not carried out"
    carried_out(answer(batch.code))
    done = review_batch.last_done()
    assert datetime.now(UTC) - done < timedelta(minutes=1)
    late = [note(f"late{i}")[0] for i in range(3)]
    for item in late:
        shown(item)
    assert not triage_reminder.lines(done + timedelta(days=9))
    assert triage_reminder.lines(done + timedelta(days=11))


def test_a_message_that_was_due_and_got_lost_fails_the_unit(_notes, _phone, monkeypatch):
    monkeypatch.setattr(notify, "push_until_sent", lambda lines, **how: False)
    assert triage_reminder.main() == 1
    monkeypatch.setattr(settings, "kb_notify_topic", "")
    assert triage_reminder.main() == 0, "without a channel there is nobody to tell"


def test_the_words_of_the_message_start_the_skill():
    """The owner says what the message tells them to say, so the skill has to answer to it."""
    head = (REPO / "contrib/claude/kb-triage/SKILL.md").read_text("utf-8").split("---")[1]
    assert '"do the triage"' in head
    assert 'say to Claude Code on the server: "do the triage"' in Path(
        triage_reminder.__file__
    ).read_text("utf-8")


def test_the_timer_fires_twice_a_month_and_only_the_timer_starts_the_service():
    timer = (REPO / "systemd/kb-triage-reminder.timer").read_text("utf-8")
    service = (REPO / "systemd/kb-triage-reminder.service").read_text("utf-8")
    assert re.search(r"^OnCalendar=\*-\*-01,15 10:13$", timer, re.M)
    assert re.search(r"^Persistent=true$", timer, re.M), "a day without power is caught up"
    assert "\n[Install]" not in service and "-m kbworker.triage_reminder\n" in service
    installer = (REPO / "scripts/install_systemd.sh").read_text("utf-8")
    assert "\nsystemctl --user enable --now kb-triage-reminder.timer\n" in installer


def test_nothing_is_written_by_the_question_whether_one_is_due(_notes):
    from tests.review_batch_notes import everything

    before = everything()
    assert triage_reminder.lines() and everything() == before
    assert "no batch yet" in kb_review("batches")
