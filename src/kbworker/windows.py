"""kbworker.windows — how much text ONE extraction call may carry, and the cut.

Split from :mod:`kbworker.prep` to make room under the 300-line ratchet: this module
decides WHERE the assembled text of a session is cut, ``prep`` turns the windows into
jobs. ``prep`` and ``consolidate`` re-import every name.
"""

from __future__ import annotations

from bisect import bisect_right
from itertools import accumulate

from kbcore.chunk import _enc, count_tokens
from kbcore.config import settings
from kbworker.session_text import _hard_split

# A chat prompt over num_ctx-1 tokens is cut by Ollama TO ~num_ctx/2, keeping the
# first n_keep (4) tokens + the tail, so an oversized job loses the SYSTEM PROMPT and
# the model is handed an instruction-less tail slice. Measured 2026-07-31: a
# 1,034,082-token prompt was cut to 8,194 tokens ("truncating input prompt" x13
# in journald) — SILENTLY, because Ollama returns 200 with a plausible-looking
# empty extraction. Assembled group text is therefore split into windows that
# fit, and ``prep._warn_if_oversized`` is the tripwire that keeps this class of
# failure loud if anything ever bypasses the split again.
EXTRACT_PROMPT_OVERHEAD_TOKENS = 1024  # system prompt + JSON schema + output headroom
# cl100k (the vendored counter) is not qwen3's tokenizer. On ordinary prose/code
# the two are close; the margin absorbs the residual mismatch so a window that
# counts as fitting under cl100k cannot overflow the qwen ceiling.
TOKENIZER_SAFETY = 1.15
# The margin does not hold for padding and ruled lines: cl100k packs up to 128 bytes of
# them into one token, other tokenizers far fewer. Ordinary text (3.5 to 4.5 bytes per
# token) never reaches this second limit.
MAX_BYTES_PER_TOKEN = 6
# The tokenizer raises on about a million spaces in a row, so it gets a longer line in parts.
MAX_LINE_BYTES = 200_000


def window_budget_tokens() -> int:
    """Tokens ONE extraction call may carry: num_ctx/2 minus prompt overhead.

    CONSERVATIVE: Ollama truncates only a prompt over num_ctx-1 (16,383 at 16384), and
    then cuts it TO ~num_ctx/2 (8,194; "truncating input prompt" in journald, keep=4 so
    the SYSTEM PROMPT is what truncation drops); the other half stays free (KB 55589).
    """
    return max(512, int(settings.kb_llm_num_ctx) // 2 - EXTRACT_PROMPT_OVERHEAD_TOKENS)


def _token_ceiling() -> int:
    """The cl100k count a window must stay under to fit the qwen budget."""
    return max(256, int(window_budget_tokens() / TOKENIZER_SAFETY))


def _byte_ceiling() -> int:
    """The bytes a window must stay under, whatever the token count says."""
    return window_budget_tokens() * MAX_BYTES_PER_TOKEN


def _fit_windows(text: str) -> list[str]:
    """Split assembled text into windows GUARANTEED to fit one extraction call.

    Lines are added until the next one would pass :func:`_token_ceiling`, by real token
    count: every window costs a full round of extractors and judges, so a window that is
    not full is wasted reading time. Only a line above the ceiling by itself is sliced.
    :func:`_byte_ceiling` closes a window of padding or ruled lines earlier.

    The windows joined together are the text, except that a window of nothing but
    whitespace is dropped. The cut is greedy from the start, so text added at the end
    changes only the last window: :mod:`kbcore.queue_checkpoint` can skip all others.
    """
    ceiling = _token_ceiling()
    max_bytes = _byte_ceiling()
    lines = [
        part
        for line in text.splitlines(keepends=True)
        for part in _hard_split(line, MAX_LINE_BYTES)
    ]
    sizes = [len(line.encode("utf-8")) for line in lines]
    # An empty line after a line of text costs nothing: "\n\n" is one token, like "\n".
    # Counting it would leave a window of short paragraphs a tenth empty.
    counts = [
        0 if line == "\n" and prev != "\n" else count_tokens(line)
        for prev, line in zip(["\n", *lines], lines, strict=False)
    ]
    out: list[str] = []
    i = 0
    while i < len(lines):
        if counts[i] > ceiling or sizes[i] > max_bytes:
            # The rest of a sliced line opens the next window instead of being one.
            *full, lines[i] = _slice_line(lines[i], ceiling, max_bytes)
            counts[i], sizes[i] = count_tokens(lines[i]), len(lines[i].encode("utf-8"))
            out.extend(full)
        end, used, size = i, 0, 0
        while end < len(lines):
            used += counts[end]
            size += sizes[end]
            if used > ceiling or size > max_bytes:
                break
            end += 1
        window = "".join(lines[i:end])
        # The sum is only an estimate, because tokens can merge differently across a line
        # end. The joined text decides; one line alone fits, so this always ends.
        while (over := count_tokens(window) - ceiling) > 0:
            while over > 0 and end > i + 1:
                end -= 1
                over -= counts[end]
            window = "".join(lines[i:end])
        out.append(window)
        i = end
    return [w for w in out if w.strip()] or [""]


def _slice_line(line: str, ceiling: int, max_bytes: int) -> list[str]:
    """Cut one oversized line into pieces of at most ``ceiling`` tokens and ``max_bytes``.

    A token can end inside a multi-byte character, so each cut backs off to a character
    boundary: decoding the tokens themselves would put U+FFFD on both sides of it.
    """
    data = line.encode("utf-8")
    tokens = _enc.encode(line, disallowed_special=())
    ends = list(accumulate(len(b) for b in _enc.decode_tokens_bytes(tokens)))
    out: list[str] = []
    start = 0
    while start < len(data):
        first = bisect_right(ends, start)  # the token that holds the byte at `start`
        take = ceiling
        while True:
            stop = min(ends[min(first + take, len(ends)) - 1], start + max_bytes)
            while stop < len(data) and stop > start and data[stop] & 0xC0 == 0x80:
                stop -= 1
            if stop == start:  # the tokens taken cover only a part of one character
                stop += 1
                while stop < len(data) and data[stop] & 0xC0 == 0x80:
                    stop += 1
            piece = data[start:stop].decode("utf-8")
            # A slice can count higher on its own than inside the line. One token is at
            # most 128 bytes, below the smallest ceiling (256), so this always ends.
            over = count_tokens(piece) - ceiling
            if over <= 0:
                break
            take = max(1, take - over)
        out.append(piece)
        start = stop
    return out
