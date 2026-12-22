"""Where the text of a session is cut into extraction windows (kbworker.windows).

Every window costs a full round of extractors and judges. The old cut took a number of
bytes first and then sliced what was over the token ceiling, so nearly every full window
left a small rest that became a window of its own: 413 windows where 247 were enough,
measured on 17 sessions. These tests pin the three promises of the cut: no window over
the ceiling, windows that are full, and no character lost or changed.
"""

from __future__ import annotations

import base64
import random
import time

import pytest

from kbcore.chunk import count_tokens
from kbcore.config import settings
from kbworker import prep, windows

WORDS = "the drain reads a window of text and then asks every model about src/kbcore/db.py".split()


def _prose(n_lines: int, seed: int = 1) -> str:
    """Session-like text: paragraphs of different length with an empty line between them."""
    rng = random.Random(seed)
    lines = (" ".join(rng.choices(WORDS, k=rng.randrange(3, 60))) for _ in range(n_lines))
    return "\n\n".join(lines)


def _check(text: str) -> list[str]:
    cut = windows._fit_windows(text)
    ceiling = windows._token_ceiling()
    assert all(count_tokens(w) <= ceiling for w in cut), "a window is over the ceiling"
    return cut


def test_the_windows_are_full_and_break_at_line_ends():
    text = _prose(3000)
    cut = _check(text)
    assert "".join(cut) == text
    assert all(w.endswith("\n") for w in cut[:-1]), "a window ends inside a line"
    fill = [count_tokens(w) / windows._token_ceiling() for w in cut[:-1]]
    assert len(fill) > 10 and min(fill) > 0.95, f"a window is not full: {min(fill):.2f}"


def test_only_a_line_above_the_ceiling_is_sliced_and_its_rest_is_filled_up():
    rng = random.Random(42)
    blob = base64.b64encode(rng.randbytes(40_000)).decode()
    before, after = "User: here it is\n", "\nAssistant: thanks\n" + _prose(20)
    cut = _check(before + blob + after)
    assert "".join(cut) == before + blob + after
    assert cut[0] == before
    assert cut[-1].endswith(after), "the rest of the line became a window of its own"
    sliced = [count_tokens(w) for w in cut[1:-1]]
    assert sliced and min(sliced) > 0.95 * windows._token_ceiling()


@pytest.mark.parametrize("unit", ["漢字", "é😀", "👩‍👩‍👧", "\u0f3c\U00012345"])
def test_a_slice_never_cuts_a_character_in_two(unit):
    """A token can hold a part of a character: decoding a slice put U+FFFD at the cut."""
    text = "x" + unit * 20_000
    cut = _check(text)
    assert len(cut) > 1
    assert "\ufffd" not in "".join(cut)
    assert "".join(cut) == text


def test_a_million_spaces_in_one_line_do_not_fail_the_session():
    """The tokenizer raises on a run of about a million spaces. The queue rows of a session
    are joined before the cut, so such a line can arrive whole."""
    text = _prose(20) + "\npasted: x" + " " * 1_100_000 + "y\n" + _prose(20, seed=2)
    cut = _check(text)
    assert "".join("".join(cut).split()) == "".join(text.split()), "text was lost"


@pytest.mark.parametrize(
    "text",
    [("ok done".ljust(200) + "\n") * 2000, ("─" * 120 + "\n") * 1000, "=" * 150_000, "─" * 50_000],
    ids=["padded", "ruled", "one long line", "one long line of wide characters"],
)
def test_a_window_of_padding_is_limited_in_bytes(text):
    """cl100k counts padding far cheaper than other tokenizers do: by its count alone such a
    window held 250 KB, and a model that counts higher would lose the system prompt."""
    cut = _check(text)
    assert "".join(cut) == text
    limit = windows.window_budget_tokens() * windows.MAX_BYTES_PER_TOKEN
    sizes = [len(w.encode()) for w in cut]
    assert max(sizes) <= limit
    assert min(sizes[:-1]) > 0.9 * limit, "a window was closed too early"


def test_the_joined_text_decides_not_the_sum_of_the_lines(monkeypatch):
    """The sum is an estimate. Here the joined text counts higher than its lines."""
    monkeypatch.setattr(windows, "_token_ceiling", lambda: 300)

    def dearer(text: str) -> int:
        return count_tokens(text) + 3 * max(0, text.count("\n") - 1)

    monkeypatch.setattr(windows, "count_tokens", dearer)
    text = "".join(f"line {i} of the text\n" for i in range(500))
    cut = windows._fit_windows(text)
    assert "".join(cut) == text
    assert max(map(dearer, cut)) <= 300


def test_random_text_survives_the_cut(monkeypatch):
    monkeypatch.setattr(windows, "_token_ceiling", lambda: 256)
    rng = random.Random(7)
    chars = "ab é漢😀 \n\n\t.,:=-_0123{}\r\u2028"
    for _ in range(150):
        runs = (rng.choice(chars) * rng.choice((1, 1, 1, 2, 9, 40, 700)) for _ in range(400))
        text = "".join(runs)
        rest = text
        for window in _check(text):
            at = rest.index(window)
            assert not rest[:at].strip(), "text between two windows was lost"
            rest = rest[at + len(window) :]
        assert not rest.strip(), "text at the end was lost"


def test_blank_windows_are_dropped_and_an_empty_text_is_one_window(monkeypatch):
    assert windows._fit_windows("") == [""]
    assert windows._fit_windows(" \n\n") == [""]
    monkeypatch.setattr(windows, "_token_ceiling", lambda: 256)
    cut = _check("start\n" + " \n" * 2000 + "end " * 200)
    assert all(w.strip() for w in cut)
    assert cut[0].startswith("start") and cut[-1].endswith("end ")


def test_text_added_at_the_end_changes_only_the_last_window(monkeypatch):
    """kbcore.queue_checkpoint skips a window by its text, so this is what a session that
    grew keeps of the night before."""
    monkeypatch.setattr(settings, "kb_llm_num_ctx", 4096)
    text = _prose(600)
    cut = windows._fit_windows(text)
    grown = windows._fit_windows(text + "\n\n" + _prose(50, seed=2))
    assert len(cut) > 5
    assert grown[: len(cut) - 1] == cut[:-1]


def test_the_cut_is_one_pass_over_a_big_session():
    """A session can be 5 MB of text. The bound is far above what one pass takes (about
    0.3 s per MB), but encoding a growing window again for every line is far slower."""
    text = _prose(12_000)
    size_mb = len(text.encode()) / 1e6
    assert size_mb > 1.5
    t0 = time.process_time()
    windows._fit_windows(text)
    assert time.process_time() - t0 < 2 * size_mb


def test_the_drain_uses_this_cut():
    assert prep._fit_windows is windows._fit_windows
