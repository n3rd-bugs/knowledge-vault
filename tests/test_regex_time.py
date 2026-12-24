"""No regular expression of the code can be held up by an odd text.

A rule such as ``(?:a+|b)+$`` tries a row of "a" in every possible division, twice as many with
each letter, so 60 of them take longer than a night has. Such a rule looks harmless and is quick
on every ordinary text. Three of them were found in one week of December 2026: a row of dots or of
counters would have stopped the nightly pass for good, and a web request with 60 apostrophes the
server.

So every rule is tried here on texts made from the rule itself: something that a repeating part
of it takes, many times over, and then a sign that does not fit. The limit is processor time of
this process, so a busy machine changes nothing.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import pkgutil
import random
import re
import signal
from collections.abc import Iterator
from pathlib import Path
from re import _compiler, _constants, _parser  # type: ignore[attr-defined]
from typing import Any

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
PACKAGES = ("kbcore", "kbworker", "kbrest", "kbmcp", "kbweb", "kbcli")

COPIES = 60  # two ways for each copy are 2**60 ways, while a sound rule needs a moment
SAMPLES = 60  # for each repeating part of a rule
SECONDS = 10.0  # for all texts of a rule together; a sound one takes a few hundredths
_SIGNS = "ab0 1.-_\n=:,\"'\\[]()<>/*#@;|`{}+%$\té…!?&~é"
_REPEATS = (_constants.MAX_REPEAT, _constants.MIN_REPEAT, _constants.POSSESSIVE_REPEAT)
_AHEAD = (_constants.ASSERT, _constants.ASSERT_NOT)


class _Stuck(Exception):
    pass


def _parts(op: Any, av: Any) -> list[Any]:
    """The smaller rules inside one piece of a rule."""
    if op is _constants.BRANCH:
        return list(av[1])
    if op is _constants.ATOMIC_GROUP:
        return [av]
    return [av[-1]] if op in (*_REPEATS, *_AHEAD, _constants.SUBPATTERN) else []


def _loops(tree: Any, before: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], Any]]:
    """Every part of a rule that can repeat without an end, with all that stands before it."""
    for i, (op, av) in enumerate(tree):
        so_far = (*before, tree[:i])
        if op in _REPEATS and av[1] > COPIES:
            yield so_far, av[2]
        for part in _parts(op, av):
            yield from _loops(part, so_far)


def _sample(tree: Any, rng: random.Random) -> str:
    """A text that the rule takes. What can be left out or repeated is so by chance."""
    text = ""
    for op, av in tree:
        if op is _constants.LITERAL:
            text += chr(av)
        elif op in _REPEATS:
            text += "".join(_sample(av[2], rng) for _ in range(rng.randint(av[0], av[0] + 2)))
        elif op is _constants.BRANCH:
            text += _sample(rng.choice(av[1]), rng)
        elif op in (_constants.SUBPATTERN, _constants.ATOMIC_GROUP):
            text += _sample(_parts(op, av)[0], rng)
        elif op in (_constants.IN, _constants.ANY, _constants.NOT_LITERAL):
            one = _compiler.compile(_parser.SubPattern(tree.state, [(op, av)]))
            signs = [s for s in _SIGNS if one.match(s)] or [""]
            # A letter half of the time: it goes with nearly everything that stands beside it.
            text += signs[0] if rng.random() < 0.5 else rng.choice(signs)
    return text


def _texts(rule: re.Pattern[str]) -> Iterator[str]:
    rng = random.Random(0)  # the same texts in every run
    for before, loop in _loops(_parser.parse(rule.pattern, rule.flags)):
        for _ in range(SAMPLES):
            # Up to three different turns of the loop: `'x'x'x` can be more than a row of `'`.
            turns = "".join(_sample(loop, rng) for _ in range(rng.randint(1, 3)))
            row = "".join(_sample(part, rng) for part in before) + turns * COPIES
            for head in ("", "a "):
                for tail in ("", "!", "\n", "\0"):
                    yield head + row + tail


def _held_up(rule: re.Pattern[str], seconds: float) -> str | None:
    """The text that the rule cannot finish, or None."""

    def stop(*_: object) -> None:
        raise _Stuck

    before = signal.signal(signal.SIGVTALRM, stop)
    signal.setitimer(signal.ITIMER_VIRTUAL, seconds)
    text = ""
    try:
        for text in _texts(rule):
            rule.search(text)
    except _Stuck:
        return f"{text[:30]!r}… ({len(text)} signs)"
    finally:
        signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        signal.signal(signal.SIGVTALRM, before)
    return None


def _inside(value: Any) -> Iterator[re.Pattern[str]]:
    if isinstance(value, re.Pattern):
        yield value
    elif isinstance(value, (list, tuple, set, frozenset)):
        for part in value:
            yield from _inside(part)
    elif isinstance(value, dict):
        yield from _inside(list(value.values()))
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        yield from _inside([getattr(value, f.name) for f in dataclasses.fields(value)])


def _rules() -> dict[re.Pattern[str], str]:
    """Every rule of the code, and where it stands: those with a name, and those that are
    written into a call. The few that are made while the program runs are not here."""
    found: dict[re.Pattern[str], str] = {}
    for package in PACKAGES:
        paths = importlib.import_module(package).__path__
        for info in pkgutil.walk_packages(paths, package + "."):
            for name, value in vars(importlib.import_module(info.name)).items():
                for rule in _inside(value):
                    found.setdefault(rule, f"{info.name}.{name}")
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and ast.unparse(node.func).startswith("re.")
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                rule = re.compile(node.args[0].value)
                found.setdefault(rule, f"{path.relative_to(SRC)}:{node.lineno}")
    return found


@pytest.mark.parametrize(
    "rule",
    [
        r"^(?:\s|\.{3,}|…)+|(?:\s|\.{3,}|…)+$",  # quote_rules, December 2026
        r"^(?:[\w.-]+[ \t]*[:=][ \t]*\d[\d,_]*[ \t,;|]*){2,}$",  # session_noise, the same week
        r"token\s*[:=]\s*(?:\w+\s?)+;",
        r"""://\w*:(?:[^\s@/"'`\\]|['"](?![\s"'.,])|'){0,127}(?=@)""",  # scrub_rules
    ],
)
def test_such_a_rule_is_found(rule: str) -> None:
    assert _held_up(re.compile(rule), seconds=0.5)


def test_no_rule_of_the_code_is_held_up() -> None:
    rules = _rules()
    assert len(rules) > 100  # the search for the rules itself still works
    held_up = {where: text for rule, where in rules.items() if (text := _held_up(rule, SECONDS))}
    assert not held_up
