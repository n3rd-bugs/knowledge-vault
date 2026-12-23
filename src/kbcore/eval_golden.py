"""kbcore.eval_golden — is the golden file written correctly? Asked before the first search.

The cases are written by hand, and unchecked a slip is silent or shows late: a plain text in
``expect_substr`` is read letter by letter and matches any item, a quoted ``forbid_item_id``
never matches one, a forgotten ``- `` drops a whole question, and an unquoted port or version
number ends the night's test half way. So the WHOLE set is checked when it is loaded
(:func:`kbcore.eval_harness.load_golden`), and the first case that is wrong raises a
:class:`GoldenSlip`.

Its text names the case by NUMBER and the key, never by the case's own words: the file is
private, and this text reaches the journal, the terminal and the owner's phone. That is also
why a YAML error is not passed on: it quotes the line it stumbled on.

A key that the test does not know is only counted (:func:`unknown_key_cases`). It may be a note
beside a case that works, so it must not stop the night's test.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Any

import yaml

from kbcore import eval_criteria
from kbcore.items import parse_instant

#: Every key a case may hold; what they mean: kbcore.eval_harness.
CASE_KEYS = frozenset({"q", "kwargs", "expect_rank_le", *eval_criteria.CRITERIA_KEYS})
# The only search() knobs a case may forward. A misspelled name raises instead of silently
# testing nothing. type/domain/tags pin a question to a single artefact class.
ALLOWED_CASE_KWARGS = frozenset(
    {"boost_project", "expand", "as_of", "include_superseded", "type", "domain", "tags"}
)
_NUMBER_KEYS = ("expect_item_id", "expect_item_id_raw", "forbid_item_id", "expect_rank_le")
#: The first line of a case: a dash in the first column, or a dash before a known key. The
#: second form also finds a case whose dash a slip has moved, or glued to its key.
_CASE_START = re.compile(rf"-(\s|$)|\s*-\s*\{{?\s*[\"']?({'|'.join(sorted(CASE_KEYS))})[\"']?\s*:")


class GoldenSlip(ValueError):
    """A mistake in the golden file. Its text is safe to show anywhere (module docstring)."""


def shown_error(error: Exception) -> str:
    """What the report and the push may say about a test that failed: a slip in full, of any
    other error only the class, because its text may quote a private question."""
    return str(error) if isinstance(error, GoldenSlip) else type(error).__name__


def read(text: str) -> Any:
    """The file's content; :class:`GoldenSlip` when YAML cannot read it, or would drop a part."""
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        content = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):  # ValueError: a date that does not exist
        raise GoldenSlip(_unreadable(text)) from None
    for number, node in enumerate(root.value if isinstance(root, yaml.SequenceNode) else [], 1):
        pairs = node.value if isinstance(node, yaml.MappingNode) else []
        keys = [key for k, _v in pairs if (key := str(k.value)) in CASE_KEYS]
        if twice := next((key for key in keys if keys.count(key) > 1), None):
            # YAML keeps the last one and says nothing.
            raise GoldenSlip(f"golden case #{number}: {twice} stands twice, is a '- q:' missing?")
    return content


def _unreadable(text: str) -> str:
    """The first case with which YAML cannot read the file any more, and its lines.

    Found by reading up to the end of each case in turn. YAML's own word for the place is no
    help: a wrong indentation is said to begin where the whole list begins, and a date that
    does not exist has no place at all.
    """
    lines = text.splitlines(keepends=True)
    starts = [at for at, line in enumerate(lines) if _CASE_START.match(line)]
    for number, (first, end) in enumerate(pairwise([0, *starts[1:], len(lines)]), 1):
        try:
            yaml.safe_load("".join(lines[:end]))
        except (yaml.YAMLError, ValueError):
            where = f"golden case #{number}" if starts else "golden set"
            return f"{where}: not valid YAML, see lines {first + 1} to {end} of the file"
    return "golden set: not valid YAML"


def check(cases: Any) -> list[dict]:
    """``cases`` when each one is well formed; :class:`GoldenSlip` for the first that is not."""
    if not isinstance(cases, list):
        raise GoldenSlip("golden set: the file must be a list of cases that start with '- q:'")
    for number, case in enumerate(cases, 1):
        if slip := _slip(case):
            raise GoldenSlip(f"golden case #{number}: {slip}")
    return cases


def unknown_key_cases(cases: list[dict]) -> list[int]:
    """The numbers of the cases that hold a key the test does not know (module docstring)."""
    return [number for number, case in enumerate(cases, 1) if set(case) - CASE_KEYS]


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_texts(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(_is_text(v) for v in value)


def _slip(case: Any) -> str | None:
    """What is wrong with one case, in words that hold nothing of it; None when it is fine."""
    if not isinstance(case, dict):
        return "must start with 'q:' and hold 'key: value' lines"
    if not _is_text(case.get("q")):
        return "q must be a text"
    if "expect_substr" in case and not _is_texts(case["expect_substr"]):
        return "expect_substr must be a list of texts, with quotes around numbers and dates"
    for key in _NUMBER_KEYS:
        value = case.get(key, 1)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            return f"{key} must be a whole number above 0, without quotes"
    if not any(key in case for key in eval_criteria.CRITERIA_KEYS):
        return f"needs at least one of {', '.join(eval_criteria.CRITERIA_KEYS)}"
    if "expect_item_id" in case and "expect_item_id_raw" in case:
        return "expect_item_id and expect_item_id_raw are mutually exclusive"
    if "expect_rank_le" in case and not eval_criteria.has_positive(case):
        return "expect_rank_le needs a positive criterion"
    return _kwargs_slip(case.get("kwargs") or {})


def _kwargs_slip(kwargs: Any) -> str | None:
    if not isinstance(kwargs, dict):
        return "kwargs must hold 'name: value' pairs"
    if set(kwargs) - ALLOWED_CASE_KWARGS:
        return f"unknown kwargs (allowed: {', '.join(sorted(ALLOWED_CASE_KWARGS))})"
    for key in ("boost_project", "type", "domain"):
        if key in kwargs and not _is_text(kwargs[key]):
            return f"kwargs.{key} must be a text"
    if "tags" in kwargs and not _is_texts(kwargs["tags"]):
        return "kwargs.tags must be a list of texts"
    for key in ("expand", "include_superseded"):
        if isinstance(kwargs.get(key), str):  # a quoted "false" would count as true
            return f"kwargs.{key} must be true or false, without quotes"
    try:
        parse_as_of(kwargs.get("as_of", date.min))
    except Exception:  # noqa: BLE001 — its text repeats the value
        return "kwargs.as_of must be an ISO date or timestamp"
    return None


def parse_as_of(value: object) -> datetime:
    """Coerce a YAML ``as_of`` (str, bare date, or datetime) into a datetime.

    yaml.safe_load already turns unquoted ISO dates into date/datetime objects;
    quoted ones stay strings and go through the shared valid-time parser.
    search() normalizes any naive result to UTC (Invariant 7).
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, str):
        return parse_instant(value, "kwargs.as_of")
    raise ValueError(f"kwargs.as_of must be an ISO date/timestamp, got {value!r}")
