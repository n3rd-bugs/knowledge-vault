"""kbworker.help_score — the result of a count: how often did the shown notes help?

Behind ``kb eval help-score`` (PLAN.md §8). Two judges mark every case by ``eval/help_order.md``,
a third decides where they differ (:mod:`kbworker.help_marks`), and what they say is counted
here. A share of 80 cases is a rough figure, so each one comes with its 95 % range. How often
the two judges agree is counted before the third one: under 75 of 100 their marks say more about
the judges than about the notes, and the result is headed "not usable".

Everything that is printed or written here is a number, the name of a case or a file, or the
name of the KB's own project.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from math import ceil, sqrt
from pathlib import Path
from typing import Any

from kbworker.help_draw import Drawn
from kbworker.help_marks import (
    FIGURES,
    HARMLESS,
    HELPED,
    MISLEADING,
    WASTED,
    Marks,
    Pack,
    open_cases,
    open_notes,
    open_page,
    read_first,
    read_pack,
    read_third,
)
from kbworker.help_pack import CASES_PER_FILE, write_private
from kbworker.recall_after import SIGNALS
from kbworker.recall_join import TYPED

ORDER = Path(__file__).resolve().parents[2] / "eval" / "help_order.md"
#: Both judges give the same mark in so many of 100 cases, or the count says nothing.
MIN_EQUAL = 0.75
#: The same after the first file of 20: a cheap look before the other judges start.
MIN_EQUAL_PILOT = 0.70
_ALL = (HELPED, HARMLESS, WASTED, MISLEADING)
_ONLY = (
    "Use no other file, no search, no tool of the knowledge base. Return only the number of"
    " answers."
)


def orders(folder: Path, drawn: Drawn) -> list[str]:
    """What to tell the agents that judge, one line for each of them."""
    folder = folder.resolve()
    out = [
        f"You are judge {judge}. Read {ORDER} to its end. Your cases: {folder}/cases_{n}.md."
        f" Write {folder}/marks/{judge}_{n}.json. {_ONLY}"
        for n in range(1, ceil(len(drawn.cases) / CASES_PER_FILE) + 1)
        for judge in "ab"
    ]
    out += [
        f"You are judge {judge}. Read {ORDER}, part two. Your notes: {folder}/notes.md."
        f" Write {folder}/marks/notes_{judge}.json. {_ONLY}"
        for judge in ("ab" if drawn.notes else "")
    ]
    return out


def order_of_c(folder: Path) -> str:
    folder = folder.resolve()
    return (
        f"You are judge c. Read {ORDER} to its end. Your cases: {folder}/open.md."
        f" Write {folder}/marks/c.json, and {folder}/marks/notes_c.json if open.md holds notes."
        f" {_ONLY}"
    )


def score(folder: Path, own: str = "") -> tuple[bool, list[str]]:
    """Whether there is a result, and the lines to print: the result, or what is missing."""
    pack = read_pack(folder)
    a, b = read_first(folder, pack, "a"), read_first(folder, pack, "b")
    if faults := a.faults + b.faults:
        return False, [*_pilot(a, b), "no result yet:", *(f"  {fault}" for fault in faults)]
    cases, notes = open_cases(a, b), open_notes(a, b)
    third = read_third(folder, pack, cases, notes)
    if third.faults:
        write_private(folder / "open.md", open_page(pack, a, b))
        return False, [
            *_pilot(a, b),
            f"open: {len(cases)} cases and {len(notes)} notes, written to {folder}/open.md",
            *(f"  {fault}" for fault in third.faults),
            order_of_c(folder),
        ]
    result = _result(pack, a, b, third, own or str(pack.meta.get("own") or ""))
    write_private(folder / "result.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    page = _page(result, _mixed_up(a, b))
    write_private(folder / "result.md", "\n".join(page) + "\n")
    return True, page


def wilson(part: int, whole: int) -> list[float]:
    """``part`` of ``whole`` in percent, with the 95 % range after Wilson."""
    if not whole:
        return [0, 0.0, 0.0, 100.0]
    share, z = part / whole, 1.96
    middle = share + z * z / (2 * whole)
    half = z * sqrt(share * (1 - share) / whole + z * z / (4 * whole * whole))
    ends = [100 * (middle + side * half) / (1 + z * z / whole) for side in (-1, 1)]
    return [part, round(100 * share, 1), *(round(abs(end), 1) for end in ends)]


def kappa(pairs: Iterable[tuple[str, str]]) -> float:
    """Cohen's kappa: how far two judges agree beyond what chance alone would give."""
    pairs = list(pairs)
    if not pairs:
        return 0.0
    equal = sum(one == two for one, two in pairs) / len(pairs)
    ones, twos = (Counter(side) for side in zip(*pairs, strict=True))
    chance = sum(ones[mark] * twos[mark] for mark in ones) / len(pairs) ** 2
    return 1.0 if chance == 1 else round((equal - chance) / (1 - chance), 2)


def _pairs(a: Marks, b: Marks) -> list[tuple[str, str]]:
    return [(one.mark, b.cases[name].mark) for name, one in a.cases.items() if name in b.cases]


def _pilot(a: Marks, b: Marks) -> list[str]:
    """How far the judges agree in the files that both have read."""
    pairs = _pairs(a, b)
    if not pairs:
        return []
    equal = sum(one == two for one, two in pairs)
    out = [f"equal marks: {equal} of {len(pairs)} cases that both judges have read"]
    if equal < MIN_EQUAL_PILOT * len(pairs):
        out[0] += f". Under {MIN_EQUAL_PILOT:.0%} the order for the judges needs a repair first"
    if mixed := _mixed_up(a, b):
        out.append(f"mixed up: {', '.join(f'{marks} {n}' for marks, n in mixed)}")
    lost = [sum(not answer.stands for answer in marks.cases.values()) for marks in (a, b)]
    out.append(f"proofs that do not stand in the case: judge a {lost[0]}, judge b {lost[1]}")
    return out


def _mixed_up(a: Marks, b: Marks) -> list[tuple[str, int]]:
    """Which two marks the judges gave to the same case, the most frequent first."""
    counts = Counter(
        " / ".join(sorted(pair, key=_ALL.index)) for pair in _pairs(a, b) if pair[0] != pair[1]
    )
    return counts.most_common()


def _result(pack: Pack, a: Marks, b: Marks, c: Marks, own: str) -> dict[str, Any]:
    marks = {name: answer.mark for name, answer in (a.cases | c.cases).items()}
    typed = {name for name, key in pack.keys.items() if key["kind"] == TYPED}
    program = {name for name in typed if a.cases[name].program and b.cases[name].program}
    typed -= program
    helped = {name for name in typed if marks[name] == HELPED}
    pairs = _pairs(a, b)
    equal = sum(one == two for one, two in pairs)
    notes = (a.notes | c.notes).values()
    return {
        **{name: pack.meta[name] for name in FIGURES},
        "order": hashlib.sha256(ORDER.read_bytes()).hexdigest()[:12],
        "models": {
            name: ", ".join(sorted(m.models)) for name, m in {"a": a, "b": b, "c": c}.items()
        },
        "projects": len({pack.keys[name]["project"] for name in typed}),
        "cases": len(pairs),
        "equal": equal,
        "kappa": kappa(pairs),
        "usable": bool(pairs) and equal >= MIN_EQUAL * len(pairs),
        "program": sorted(program),
        "typed": _shares(marks[name] for name in typed),
        "typed_without_own_project": _shares(
            marks[name] for name in typed if pack.keys[name]["project"] != own
        ),
        "own": own,
        "judge_a": _shares(a.cases[name].mark for name in typed),
        "judge_b": _shares(b.cases[name].mark for name in typed),
        "automatic": _counts(marks[name] for name in marks if name not in typed | program),
        "helped_per_100_typed_prompts": _per_100(len(helped), len(typed), pack.meta),
        "notes": {
            "n": len(notes),
            "clear": wilson(sum(note.clear for note in notes), len(notes)),
            "holds": wilson(sum(note.lasts for note in notes), len(notes)),
            "good": wilson(sum(note.clear and note.lasts for note in notes), len(notes)),
        },
        "signals": _signals(pack.keys, helped, typed - helped),
    }


def _counts(marks: Iterable[str]) -> dict[str, int]:
    counts = Counter(marks)
    return {"n": sum(counts.values()), **{mark: counts[mark] for mark in _ALL}}


def _shares(marks: Iterable[str]) -> dict[str, Any]:
    counts = _counts(marks)
    return {"n": counts["n"], **{mark: wilson(counts[mark], counts["n"]) for mark in _ALL}}


def _per_100(helped: int, typed: int, meta: Mapping[str, Any]) -> float:
    """A search that stays silent more often makes its shares look better by that alone. Here a
    good note that was not shown any more is missed."""
    share = helped / typed if typed else 0.0
    prompts = meta["typed_prompts"]
    return round(100 * share * meta["typed_with_notes"] / prompts, 1) if prompts else 0.0


def _signals(
    keys: Mapping[str, Mapping[str, Any]], helped: set[str], others: set[str]
) -> list[dict[str, Any]]:
    """How often what the script finds by itself occurs where the notes helped, and elsewhere."""

    def having(names: set[str], signal: str) -> list[int]:
        found = [name for name in names if (keys[name]["signals"] | taken(name)).get(signal)]
        return [len(found), len(names)]

    def taken(name: str) -> dict[str, Any]:
        return {"taken words": keys[name]["taken"]}

    return [
        {"name": name, "in_helped": having(helped, name), "in_others": having(others, name)}
        for name in ("taken words", *SIGNALS)
    ]


def _page(result: Mapping[str, Any], mixed: list[tuple[str, int]]) -> list[str]:
    """The result as a page to read."""
    typed, others = result["typed"], result["automatic"]
    first, last = result["period"]
    agree = f"the same mark in {result['equal']} of {result['cases']} cases"
    out: list[str] = []
    if not result["usable"]:
        out += [
            f"# Not usable: the judges gave {agree}, and {MIN_EQUAL:.0%} are needed",
            "",
            "Repair the order for the judges, or stop the counting by judges.",
            "",
            "| Marks that were mixed up | Cases |",
            "|---|---|",
            *(f"| {marks} | {n} |" for marks, n in mixed),
            "",
        ]
    out += [
        f"# Did the shown notes help? {first} to {last}",
        "",
        f"Of {typed['n']} typed prompts with notes, the notes helped in {typed[HELPED][0]}, did no"
        f" harm in {typed[HARMLESS][0]}, wasted space in {typed[WASTED][0]} and misled in"
        f" {typed[MISLEADING][0]}.",
        "",
        f"| Mark | Typed ({typed['n']}) | 95 % range | {_own_title(result)} | Judge a | Judge b"
        f" | Automatic ({others['n']}) |",
        "|---|---|---|---|---|---|---|",
    ]
    for mark in _ALL:
        number, percent, low, high = typed[mark]
        rest, one, two = (
            f"{result[name][mark][0]} ({result[name][mark][1]} %)"
            for name in ("typed_without_own_project", "judge_a", "judge_b")
        )
        out.append(
            f"| {mark} | {number} ({percent} %) | {low} to {high} % | {rest} | {one} | {two}"
            f" | {others[mark]} |"
        )
    notes = result["notes"]
    out += [
        "",
        f"- The two judges gave {agree} (kappa {result['kappa']}).",
        f"- In the period: {result['texts']} recall texts; {result['typed_prompts']} typed prompts,"
        f" {result['typed_with_notes']} of them with notes. So the notes helped in"
        f" {result['helped_per_100_typed_prompts']} of 100 typed prompts.",
        f"- The typed cases come from {result['projects']} projects.",
    ]
    if result["program"]:
        out.append(
            "- Headed as typed, but written by a program, and left out:"
            f" {', '.join(result['program'])}."
        )
    out += [
        f"- Of {notes['n']} new notes {_range(notes['clear'])} are clear, {_range(notes['holds'])}"
        f" last longer than a moment, {_range(notes['good'])} are both.",
        f"- Order {result['order']}. Models: "
        + ", ".join(f"{judge} {model}" for judge, model in result["models"].items() if model)
        + ". Compare only counts with the same order.",
        "",
        "| Found by the script | In helped cases | In the others |",
        "|---|---|---|",
    ]
    out += [
        f"| {s['name']} | {s['in_helped'][0]} of {s['in_helped'][1]}"
        f" | {s['in_others'][0]} of {s['in_others'][1]} |"
        for s in result["signals"]
    ]
    return out


def _own_title(result: Mapping[str, Any]) -> str:
    rest = result["typed_without_own_project"]["n"]
    return f"Without {result['own']} ({rest})" if result["own"] else f"All ({rest})"


def _range(share: list[float]) -> str:
    number, percent, low, high = share
    return f"{number} ({percent} %, {low} to {high})"
