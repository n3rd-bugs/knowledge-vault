"""kbcore.quote_rules — when a verbatim quote says enough to carry a note.

The quote is the only proof that a note comes from its session: a find of the primary model,
or of two models, meets no judge that could refuse it. Being a substring is not enough for
that. A full stop, "OK" or "3" stands in every transcript, and the repair of a nearly right
quote (:mod:`kbcore.quote_repair`) asks for 95 % of the characters, which another port number
or a lost "not" still gives, while the note keeps the model's version.

Pure functions over strings; :func:`kbworker.session_mint.gate_quotes` applies them, and
:mod:`kbworker.dedupe` asks :func:`changed_fact` about two confirmed notes.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

#: Characters that a quote of prose needs to point at one passage.
MIN_CHARS = 15
_MIN_LETTERS = 4  # letters and digits in any quote; a shorter match can also be chance
_MAX_WORD = 40  # how far a span may grow to the end of a word: not along a blob

# A dropped or added negation turns a sentence round. English, Urdu in both scripts, German,
# French and Spanish; other languages have only the numbers. A word that both texts have
# counts on both sides and changes nothing. "_not_" is the word with emphasis, "not_ready" a name.
_NEGATION = re.compile(
    r"(?<!\w)_*(?:not|no|never|none|nor|neither|without|cannot|nothing|nobody"
    r"|(?:do|does|did|is|are|was|were|ca|wo|has|have|had|should|would|could|must|need)n['’]?t"
    r"|نہیں|نہ|مت|بغیر|nahi|nahin|nahien|mat|baghair|bina"
    r"|nicht|kein\w*|nie|niemals|ohne|pas|jamais|sans|nunca|sin)_*(?!\w)",
    re.IGNORECASE,
)
_NEGATION_BEFORE = re.compile(
    rf"""(?:{_NEGATION.pattern}|(?<!\w)no\s+longer(?!\w))[\s*"'“‘`(]*\Z""", re.IGNORECASE
)
_OPPOSITE = re.compile(r"un|in|im|il|ir|non|dis", re.IGNORECASE)  # "stable" of "unstable"
_NUMBER = re.compile(r"0x[0-9a-f]+|\d+(?:[.:]\d+)*", re.IGNORECASE)
_NUMBER_JOIN = re.compile(r"(?<=\d)[.:](?=\d)")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_LIST_NUMBER = re.compile(r"(?m)^[ \t]*\d{1,2}[.)][ \t]+")  # a longer one can be a port or a year
# Where a sentence, a paragraph or a list entry begins. A new line alone can be a wrapped one.
_BEGIN = re.compile(r"\A|[.!?:;][^\w\s]*\s+|\n\s*\n\s*|\n[ \t]*(?=(?:[-*+]|\d{1,2}[.)])[ \t])")
_SENTENCE_END = re.compile(r"[^\W\d][.!?]\W*$")  # "1. " is the number of a list entry
# How a model says that the passage goes on: no word of it, and nothing that it changed. "++" gives
# nothing back: a row of 60 dots, as in a table of contents, can be divided in a billion ways.
_DOTS = r"(?:\s++|\.{3,}+|…|\[(?:\.{3}|…)\])++"
_LEFT_OUT = re.compile(rf"^{_DOTS}|{_DOTS}$")


def points_nowhere(quote: str, note: str) -> bool:
    """Whether ``quote`` is too short to show where ``note`` (its title and body) comes from.

    Prose needs :data:`MIN_CHARS` characters; a Chinese, Japanese or Korean one says as much
    as three letters. Less is enough for a setting or an identifier (``num_ctx=16384``), and
    for two words or more that the note repeats as they stand (``git gc``): such a note is
    about exactly that text. One plain word or a bare number stands in any transcript.
    """
    quote = quote.strip()
    if sum(c.isalnum() for c in quote) < _MIN_LETTERS:
        return True
    if len(quote) + 2 * sum(_is_wide(c) for c in quote) >= MIN_CHARS:
        return False
    words = [w.strip(".,;:!?()[]\"'`") for w in quote.split()]
    if any(re.search(r"[^\W\d_]", w) and re.search(r"[\d_=/\\.:@$]", w) for w in words):
        return False
    said = " ".join(note.replace("`", "").split()).casefold()
    return len(words) < 2 or " ".join(words).casefold() not in said


def true_span(span: str, quote: str, text: str) -> str:
    """The passage of ``text`` that ``quote`` copies, in whole words.

    A located ``span`` is a window about as long as the quote. When the copy lost some commas
    the true passage is longer, so the window ends too early, in the middle of a word or
    before a last "not". Matching the two texts against each other finds both ends."""
    at, quote = text.find(span), _LEFT_OUT.sub("", quote)
    if span == quote:  # only the space around it was wrong, and it can be of any length
        return span
    reach = len(quote) // 10 + 8  # more than what 95 % of the characters leaves open
    left = max(0, at - 2 * reach)
    region = text[left : at + len(span) + 2 * reach]
    blocks = SequenceMatcher(None, region, quote, autojunk=False).get_matching_blocks()[:-1]
    if not blocks:
        return span
    longest = max(range(len(blocks)), key=lambda i: blocks[i].size)
    first = last = blocks[longest]
    # A letter or two can also match by chance in the text around the passage: only close by.
    for b in reversed(blocks[:longest]):
        if (first.a - b.a) - (first.b - b.b) > (reach if b.size >= _MIN_LETTERS else _MIN_LETTERS):
            break
        first = b
    for b in blocks[longest + 1 :]:
        if (b.a - last.a) - (b.b - last.b) > (reach if b.size >= _MIN_LETTERS else _MIN_LETTERS):
            break
        last = b
    # A changed or lost word at either end has no match, but it has its place in the passage.
    copied = start = left + first.a
    end = left + last.a + last.size
    start -= _unmatched(quote[: first.b], text[start])
    end += _unmatched(quote[last.b + last.size :], text[end - 1])
    start, end = max(0, start), min(len(text), end)
    for _ in range(_MAX_WORD):
        start -= _inside_a_word(text, start)
        end += _inside_a_word(text, end)
    # In front it can also be a word of the model's own ("Note: "). The text before then has a
    # few letters of it at most, and the passage does not begin in the sentence before. A front
    # that ends like a sentence ("Always. ") is none: there the copy began in that one.
    own = all(b.size <= _MIN_LETTERS for b in blocks[: blocks.index(first)])
    if own and not _SENTENCE_END.search(quote[: first.b]):
        begins = (m.end() for m in _BEGIN.finditer(text, left, end))
        start = next((b for b in begins if start <= b <= copied + 1), start)
    return text[start:end]


def _unmatched(rest: str, neighbour: str) -> int:
    """How far an end of the quote without a match reaches into the text. Punctuation alone
    does not, unless it follows a space: then a word is missing before it."""
    return len(rest) if neighbour.isspace() or any(c.isalnum() for c in rest) else 0


def _inside_a_word(text: str, i: int) -> bool:
    """Chinese and Japanese write no spaces, so there every place counts as a boundary."""
    pair = text[i - 1 : i + 1] if 0 < i < len(text) else " "
    return pair.replace("_", "a").isalnum() and not any(map(_is_wide, pair))


def _is_wide(c: str) -> bool:
    return unicodedata.east_asian_width(c) in ("W", "F")


def _cuts_word_or_number(text: str, i: int) -> bool:
    if not 0 < i < len(text):
        return False
    if _inside_a_word(text, i) or text[i - 1 : i + 1].isdecimal():
        return True
    # Either side of the point in 12.5 is inside the number.
    return any(
        join.match(text, i - 1) or join.match(text, i) for join in (_NUMBER_JOIN, _THOUSANDS)
    )


def whole_passage(span: str, text: str) -> str | None:
    """``span`` completed to whole words and numbers, at the first place in ``text`` where that
    says the same. None if there is none: "port 880" of "port 8803", or the words behind a "not"."""
    at = text.find(span)
    while at >= 0:
        start, end = at, at + len(span)
        while start > at - _MAX_WORD and _cuts_word_or_number(text, start):
            start -= 1
        while end < at + len(span) + _MAX_WORD and _cuts_word_or_number(text, end):
            end += 1
        whole = text[start:end]
        if not (
            changed_fact(span, whole)
            or _OPPOSITE.fullmatch(text, start, at)
            or _NEGATION_BEFORE.search(text, max(0, start - 2 * _MAX_WORD), start)
        ):
            return whole
        at = text.find(span, at + 1)
    return None


def changed_fact(quote: str, span: str) -> str | None:
    """What the model's ``quote`` says differently from the true ``span``: a number or a
    negation; None when they agree. The number in front of a list entry is no fact."""
    quote = _LEFT_OUT.sub("", quote)
    if not _same_numbers(quote, span) and not _same_numbers(
        _LIST_NUMBER.sub("", quote), _LIST_NUMBER.sub("", span)
    ):
        return "a number"
    if len(_NEGATION.findall(quote)) != len(_NEGATION.findall(span)):
        return "a negation"
    return None


def _same_numbers(a: str, b: str) -> bool:
    """A comma, with or without a space, divides the numbers of a list or the thousands of one
    number. The texts agree when they do so in one of the two readings."""
    return _numbers(a) == _numbers(b) or (
        _numbers(_THOUSANDS.sub("", a)) == _numbers(_THOUSANDS.sub("", b))
    )


def _numbers(text: str) -> list[str]:
    """The numbers in order, in ASCII digits."""
    found = _NUMBER.findall(text.lower())
    return ["".join(str(int(c)) if c.isdecimal() else c for c in n) for n in found]
