"""A slip in the hand-written golden file shows at once, by case NUMBER and never by its words.

The file is private, so every message here is searched for the words of the case it is about.
All cases are invented. No database: a wrong file must be refused before the first search.
"""

from __future__ import annotations

import logging
import traceback

import pytest

from kbcore import eval_golden, eval_harness
from kbworker import digest_health_lines, eval_sentinel

GOOD = '- q: "which invented acme valve sticks in winter"\n  expect_substr: ["valve 7"]\n'
QUESTION = '- q: "who oils the globex pump"\n'
SECRET = ("globex", "pump", "zanzibar", "8443", "acme", "valve")  # words of the two cases


@pytest.fixture()
def golden(tmp_path, monkeypatch):
    """Write the golden file the harness loads."""
    path = tmp_path / "golden.yaml"
    monkeypatch.setattr(eval_harness, "GOLDEN_PATH", path)
    return lambda text: path.write_text(text, encoding="utf-8")


def _refused() -> str:
    """The refusal of the golden file as a log line would show it, traceback included."""
    with pytest.raises(eval_golden.GoldenSlip) as caught:
        eval_harness.load_golden()
    shown = "".join(traceback.format_exception(caught.value))
    assert not [word for word in SECRET if word in shown], shown
    return str(caught.value)


@pytest.mark.parametrize(
    ("keys", "named"),
    [
        ("  expect_substr: zanzibar\n", "expect_substr must be a list"),
        ("  expect_substr: [8443]\n", "expect_substr must be a list"),
        ("  expect_substr: [2026-12-25]\n", "expect_substr must be a list"),
        ('  expect_substr: ["zanzibar", " "]\n', "expect_substr must be a list"),
        ("  expect_substr: []\n", "expect_substr must be a list"),
        ('  expect_item_id: "8443"\n', "expect_item_id must be a whole number"),
        ("  expect_item_id_raw: yes\n", "expect_item_id_raw must be a whole number"),
        ('  forbid_item_id: "8443"\n', "forbid_item_id must be a whole number"),
        ("  forbid_item_id: [8443]\n", "forbid_item_id must be a whole number"),
        ("  expect_item_id: 5\n  expect_rank_le: 0\n", "expect_rank_le must be a whole number"),
        ("  forbid_item_id: 5\n  expect_rank_le: 1\n", "expect_rank_le needs a positive"),
        ("  expect_item_id: 5\n  expect_item_id_raw: 5\n", "expect_item_id and expect_item_id_raw"),
        ('  expect_substrings: ["zanzibar"]\n', "needs at least one of expect_substr"),
        ("  expect_item_id: 5\n  kwargs: zanzibar\n", "kwargs must hold"),
        ("  expect_item_id: 5\n  kwargs: {zanzibar: 1}\n", "unknown kwargs (allowed: as_of, "),
        ("  expect_item_id: 5\n  kwargs: {type: 8443}\n", "kwargs.type must be a text"),
        ("  expect_item_id: 5\n  kwargs: {domain: [zanzibar]}\n", "kwargs.domain must be a text"),
        ("  expect_item_id: 5\n  kwargs: {boost_project: 8443}\n", "kwargs.boost_project must be"),
        ('  expect_item_id: 5\n  kwargs: {tags: "zanzibar"}\n', "kwargs.tags must be a list"),
        ('  expect_item_id: 5\n  kwargs: {expand: "false"}\n', "kwargs.expand must be true or"),
        (
            '  expect_item_id: 5\n  kwargs: {include_superseded: "false"}\n',
            "kwargs.include_superseded must be true or",
        ),
        ('  expect_item_id: 5\n  kwargs: {as_of: "zanzibar"}\n', "kwargs.as_of must be an ISO"),
        ("  expect_item_id: 5\n  kwargs: {as_of: 8443}\n", "kwargs.as_of must be an ISO"),
        # The next case without its "- ": YAML would keep the second question only.
        ('  expect_item_id: 5\n  q: "zanzibar"\n  expect_item_id: 6\n', "q stands twice"),
        ("  expect_item_id: 5\n  expect_item_id: 6\n", "expect_item_id stands twice"),
    ],
)
def test_a_slip_names_the_case_by_number_and_the_key(golden, keys, named):
    golden(GOOD + QUESTION + keys + GOOD)
    assert f"golden case #2: {named}" in _refused()


@pytest.mark.parametrize("q", ["8443", '" "', "[zanzibar]"])
def test_a_question_must_be_a_text(golden, q):
    golden(f"{GOOD}- q: {q}\n  expect_item_id: 5\n")
    assert _refused() == "golden case #2: q must be a text"


@pytest.mark.parametrize(
    "broken",
    [
        # Wrong indentation. YAML itself says that this began where the whole list begins.
        QUESTION + 'expect_substr: ["zanzibar"]\n',
        QUESTION + ' expect_substr: ["zanzibar"]\n',
        QUESTION + '\texpect_substr: ["zanzibar"]\n',
        " " + QUESTION + '   expect_substr: ["zanzibar"]\n',
        "  " + QUESTION + '    expect_substr: ["zanzibar"]\n',
        '-q: "who oils the globex pump"\n  expect_substr: ["zanzibar"]\n',
        # A quote or a bracket that stays open runs into the next case; a colon in a bare text.
        QUESTION + '  expect_substr: ["zanzibar\n',
        QUESTION + '  expect_substr: ["zanzibar"\n',
        "- q: who oils: the globex pump\n  expect_item_id: 5\n",
        # YAML names no place for these: a date that does not exist, a control character.
        QUESTION + "  expect_substr: [2026-99-99]\n",
        QUESTION + '  expect_substr: ["zanzibar\x07"]\n',
    ],
)
def test_what_yaml_cannot_read_is_named_by_case_and_lines(golden, broken):
    golden(GOOD + broken + GOOD)
    assert _refused() == "golden case #2: not valid YAML, see lines 3 to 4 of the file"


def test_the_case_is_counted_however_the_ones_before_it_are_written(golden):
    before = (
        "# invented\n\n"
        + GOOD
        + '- expect_item_id: 5\n  q: "who oils the globex pump"\n'
        + '- {"q": "who oils the globex pump", expect_item_id: 5}\n'
        + '- note: zanzibar\n  q: "who oils the globex pump"\n  expect_item_id: 5\n'
        + QUESTION
        + '  expect_substr:\n    - "zanzibar"\n    - "8443"\n'
    )
    golden(before + QUESTION + "expect_item_id: 5\n" + GOOD)
    assert _refused() == "golden case #6: not valid YAML, see lines 15 to 16 of the file"
    golden(before + "---\n" + GOOD)  # a ruled line starts a second document
    assert _refused() == "golden case #5: not valid YAML, see lines 11 to 15 of the file"
    golden("q: who oils: the globex pump\n")
    assert _refused() == "golden set: not valid YAML, see lines 1 to 1 of the file"


def test_an_entry_that_is_no_case_is_refused(golden):
    golden(GOOD + "- zanzibar\n")
    assert _refused().startswith("golden case #2: must start with 'q:'")


def test_a_file_that_is_no_list_is_refused(golden):
    golden('q: "who oils the globex pump"\nexpect_item_id: 5\n')
    assert "must be a list of cases" in _refused()


def test_every_shape_that_works_is_accepted(golden, caplog):
    golden(
        GOOD
        + QUESTION
        + "  expect_item_id: 5\n  expect_rank_le: 1\n  forbid_item_id: 6\n"
        + "  kwargs: {boost_project: globex, expand: false, as_of: 2026-01-02, type: decision}\n"
        + QUESTION
        + "  expect_item_id_raw: 5\n"
        + '  kwargs: {include_superseded: 1, as_of: "2026-01-02T03:04:05Z", tags: ["hw:x"]}\n'
        + QUESTION
        + "  forbid_item_id: 6\n  kwargs:\n"
    )
    assert len(eval_harness.load_golden()) == 4
    assert caplog.records == []
    golden("# no case yet\n")
    assert eval_harness.load_golden() == []


def test_the_whole_set_is_checked_before_the_first_search(monkeypatch):
    monkeypatch.setattr(eval_harness, "search", lambda *_a, **_k: pytest.fail("a search ran"))
    cases = [{"q": "a", "expect_item_id": 1}, {"q": "b", "expect_substr": "zanzibar"}]
    with pytest.raises(eval_golden.GoldenSlip, match="golden case #2: expect_substr"):
        eval_harness.evaluate(golden=cases)


def test_an_unknown_key_is_counted_by_number_and_stops_nothing(golden, caplog, monkeypatch):
    remarks = "  zanzibar: true\n  zanzibar: false\n"  # the same remark twice is no slip either
    golden(GOOD + QUESTION + "  expect_item_id: 5\n" + remarks)
    assert len(eval_harness.load_golden()) == 2
    (line,) = [record.getMessage() for record in caplog.records]
    assert line == "golden set: 1 case(s) hold a key that the test does not know: #2"

    monkeypatch.setattr(eval_harness, "evaluate", lambda golden=None: ([], 1.0, 1.0))
    monkeypatch.setattr(eval_sentinel, "_detect_regression", lambda counts, hit, mrr: None)
    monkeypatch.setattr(eval_sentinel, "TRUST_METRIC_ENABLED", False)
    counts: dict = {}
    eval_sentinel.run_sentinel(counts)
    assert (counts["eval_status"], counts["eval_unknown_key_cases"]) == ("ok", [2])
    golden(GOOD)
    eval_sentinel.run_sentinel(clean := {})
    assert "eval_unknown_key_cases" not in clean


def test_the_push_names_the_case_that_stopped_the_test(golden, caplog):
    golden(GOOD + QUESTION + "  expect_substr: zanzibar\n")
    counts: dict = {}
    with caplog.at_level(logging.INFO):
        eval_sentinel.run_sentinel(counts)
    assert counts["eval_status"] == "error"
    (line,) = digest_health_lines.health_alert_lines(counts)
    assert line == (
        "ALERT: search test did not run (golden case #2: expect_substr must be a list of texts, "
        "with quotes around numbers and dates)"
    )
    assert line.isascii() and not [word for word in SECRET if word in caplog.text + str(counts)]


def test_any_other_error_still_shows_its_class_only():
    assert eval_golden.shown_error(ValueError("who oils the globex pump")) == "ValueError"
