"""File-size ratchet.

CLAUDE.md asks for files under ~300 lines of CODE. Comments, docstrings and blank lines are
free (owner, 2026-12-23): they were 41 % of all lines, so the old count split small features
into several files and made explanations expensive. Enforced mechanically:

* a file NOT in ``tests/size_ratchet.json`` must be <= 300 lines of code;
* a file IN the baseline may not grow past its recorded size + SLACK;
* a baseline entry that is more than SLACK above the file's real size fails too,
  so the baseline only ever ratchets DOWN toward 300.

Pure filesystem — no git, no DB, no network.
"""

from __future__ import annotations

import ast
import io
import json
import tokenize
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
BASELINE_PATH = Path(__file__).resolve().parent / "size_ratchet.json"

MAX_NEW_FILE_LINES = 300
# Slack so a genuine bugfix in an oversized file does not have to fight the
# ratchet (or edit the baseline) for a couple of lines.
SLACK = 25

# Generated / vendored trees never count against the ratchet.
SKIP_PARTS = {"vendor", "node_modules", "__pycache__", ".venv", "build", "dist"}


def _load_baseline() -> dict[str, int]:
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


_NOT_CODE = {
    tokenize.COMMENT,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.ENCODING,
    tokenize.ENDMARKER,
}


def _code_lines(text: str) -> int:
    """Lines that hold code. A string that is a statement of its own (a docstring) is
    documentation; every other string counts in full, a query in SQL above all."""
    lines: set[int] = set()
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type not in _NOT_CODE:
            lines.update(range(token.start[0], token.end[0] + 1))
    for node in ast.walk(ast.parse(text)):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            lines.difference_update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return len(lines)


def _line_count(path: Path) -> int:
    return _code_lines(path.read_text(encoding="utf-8"))


def _source_files() -> list[Path]:
    return sorted(
        p for p in SRC_ROOT.rglob("*.py") if not SKIP_PARTS & set(p.relative_to(REPO_ROOT).parts)
    )


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def test_only_code_counts() -> None:
    text = '''"""Module docstring

over three lines."""

import os  # a remark behind code changes nothing

# a comment of its own


def f(a: int) -> str:
    """What it does."""
    query = """
    SELECT 1
    """
    return query + str(a) + os.sep


class C:
    """Doc."""

    x = 1
    """What x is."""
'''
    # import, def, the query's three lines, return, class, x
    assert _code_lines(text) == 8


def test_new_files_stay_under_the_limit() -> None:
    baseline = _load_baseline()
    offenders = {
        _rel(p): _line_count(p)
        for p in _source_files()
        if _rel(p) not in baseline and _line_count(p) > MAX_NEW_FILE_LINES
    }
    assert not offenders, (
        "These files exceed the "
        f"limit of {MAX_NEW_FILE_LINES} lines of code and are not in the ratchet baseline:\n"
        + "\n".join(f"  {k}: {v} lines of code" for k, v in sorted(offenders.items()))
        + "\n\nSplit the module (preferred). Only add an entry to "
        f"{_rel(BASELINE_PATH)} for a pre-existing file being grandfathered in, "
        "with a justification in the commit message."
    )


def test_baselined_files_do_not_grow() -> None:
    baseline = _load_baseline()
    grown: list[str] = []
    for rel, recorded in sorted(baseline.items()):
        path = REPO_ROOT / rel
        if not path.exists():
            continue  # covered by test_baseline_entries_point_at_real_files
        actual = _line_count(path)
        if actual > recorded + SLACK:
            grown.append(f"  {rel}: {actual} of code, baseline {recorded} (+{SLACK} slack)")
    assert not grown, (
        "These oversized files GREW past their recorded size:\n"
        + "\n".join(grown)
        + "\n\nEither split the file (preferred — then update its entry in "
        f"{_rel(BASELINE_PATH)} DOWN to the new size), or consciously raise its "
        "entry and justify the increase in the commit message."
    )


def test_baseline_ratchets_down() -> None:
    baseline = _load_baseline()
    stale: list[str] = []
    for rel, recorded in sorted(baseline.items()):
        path = REPO_ROOT / rel
        if not path.exists():
            continue
        actual = _line_count(path)
        if recorded - actual > SLACK:
            stale.append(f"  {rel}: baseline {recorded}, actual {actual}")
    assert not stale, (
        "The file shrank well below its baseline — ratchet the baseline DOWN so "
        "the gain is locked in:\n" + "\n".join(stale)
    )


def test_baseline_entries_point_at_real_files() -> None:
    baseline = _load_baseline()
    missing = [rel for rel in sorted(baseline) if not (REPO_ROOT / rel).exists()]
    assert not missing, (
        "Baseline entries for files that no longer exist — remove them from "
        f"{_rel(BASELINE_PATH)}:\n" + "\n".join(f"  {m}" for m in missing)
    )


def test_baseline_only_lists_oversized_files() -> None:
    baseline = _load_baseline()
    small = {rel: n for rel, n in baseline.items() if n <= MAX_NEW_FILE_LINES}
    assert not small, (
        "These baseline entries are already within the "
        f"limit of {MAX_NEW_FILE_LINES} — drop them so the plain limit applies:\n"
        + "\n".join(f"  {k}: {v}" for k, v in sorted(small.items()))
    )
