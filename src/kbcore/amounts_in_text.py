"""kbcore.amounts_in_text — where amounts in rupees stand in a text (:mod:`kbcore.scrub_amounts`).

A word for rupees can have its number behind it ("Rs 5,000"), in front ("5,000 rupees") or on
either side ("PKR"), and on the other side something else can stand: a price in "SL 4,201 (Rs
2,860)", a count in "5,000 PKR (3 trades)". One pattern for "a number beside the word" either
leaves amounts where they are or takes prices and points along. So :func:`_beside` looks at both
sides of each word and says which number is its own.

The patterns only say what an amount, a date and a word look like, and what may stand between a
word and its number. Every repetition in them has an end, so an odd text holds up nobody.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

MARK = "<amount>"

# --- what an amount looks like ---------------------------------------------------

# JSON inside JSON writes some signs in letters: \t, \u2212, \u001b[31m.
_B = r"(?:[ \t\u00a0\u202f]|\\t|\\u00a0|\\u202f)"
_SIGN = r"(?:[-+\u2212\u2013]|\\u2212)"
_COLOUR = r"(?:\x1b|\\u001b|\\x1b)\[[0-9;]{0,9}m"
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]{0,6}(?![A-Za-z])"
_DATE = (
    r"(?:(?:19|20)\d\d-\d\d(?:-\d\d)?(?!\d)|(?:19|20)\d\d(?:/\d\d?/|\.\d\d\.)\d\d?"
    r"|\d\d?(?:-\d\d?-|/\d\d?/|\.\d\d?\.)\d{2,4}(?!\d)|\d\d?:\d\d(?::\d\d(?:\.\d{1,6})?)?"
    rf"|\d\d?-{_MONTH}-\d{{2,4}}(?!\d)|\d\d?(?:st|nd|rd|th)? {_MONTH}(?: \d{{4}})?)"
)
_LAKH = r"(?i:lakhs?|lacs?|crores?|cr)(?![A-Za-z])"
_UNIT = rf"(?:{_LAKH}|(?i:k|l|m|mn|million|bn|billion|thousand|hundred)(?![A-Za-z]))"
_DIGITS = (
    r"(?:\d{1,3}(?:[,_\u00a0\u202f]\d{2,3}){0,5}[,_\u00a0\u202f]\d{3}(?!\d)"
    r"|\d{1,3}(?!\d|[,_]\d{3}(?!\d))|\d{4,15}(?!\d))(?:\.\d{1,20})?(?:[eE][-+]?\d{1,3}(?!\d))?"
)
#: What a number counts if it is no amount.
_MANY = (
    r"(?i:points?|pts?|ticks?|pips?|shares|candles|bars|trades|lots|contracts|days|hours|minutes"
    r"|times|wins|losses)"
)
_OTHER = (
    rf"(?:{_MANY}|(?i:trade|share|candle|bar|lot|contract|day|hour|minute|win|loss|signals?))"
    r"(?![A-Za-z])"
)
_NO_COUNT = rf"(?!{_B}?{_OTHER})"
_MORE = rf"(?:{_B}(?:and )?{_DIGITS}{_B}?{_UNIT}){{0,3}}"
_REST = rf"(?:{_B}(?:and )?(?=\d{{1,3}},\d|\d{{4}}){_DIGITS}{_NO_COUNT})?"
_NUMBER = (  # "5,000", "12k", "5 lakh 20 thousand", "1 lakh 25,000"
    rf"(?>{_DIGITS}{_B}?{_LAKH}{_MORE}{_REST}"
    rf"|{_DIGITS}(?:{_B}?{_UNIT}{_MORE})?)(?:/[-=])?\+?"
)
_ONE = rf"(?:{_SIGN}{_B}?)?(?!{_DATE}){_NUMBER}"
_LARGE = rf"(?={_SIGN}?{_B}?(?:\d{{3}}|\d{{1,3}}[,_]\d|\d+(?:\.\d+)?{_B}?{_UNIT}))"
# Ranges. With blanks around the sign the second number can also be something else, as in
# "Rs 5,000 - 4 of 7 won".
_WIDE = rf"(?:{_B}{{1,2}}(?:[-\u2013/\u2192]|->|and|or){_B}{{1,2}}{_LARGE}{_ONE}{_NO_COUNT})"
_TO = rf"(?:{_B}{{1,2}}to{_B}{{1,2}}{_ONE}{_NO_COUNT})"
_TIGHT = rf"(?:[-\u2013/]{_SIGN}?{_NUMBER}{_NO_COUNT})"
_ONE_UNIT = (
    rf"(?:{_DIGITS}{_B}{{1,2}}(?:[-\u2013]|or){_B}{{1,2}}{_DIGITS}{_B}?{_UNIT})"  # 1 - 2 lakh
)
#: A marker counts as an amount as well, so a text that comes a second time stays as it is.
_AMOUNT = (
    rf"(?:{MARK}|{_ONE_UNIT}|{_LARGE}{_ONE}(?:{_WIDE}|{_TO}){{1,3}}"
    rf"|{_ONE}(?:{_TO}|{_TIGHT}{{0,3}}))"
)

# --- the words, and what may stand between one and its number --------------------

# A word also begins behind a line break that is written as \n, behind a colour and in "5kRs".
_BEGIN = r"(?:(?<![A-Za-z_])|(?<=\\[nrt])|(?<=[\d\[;]m)|(?<=\d[kK]))"
_CODES = r"(?i:usd|eur|gbp|aed|sar|xau)"  # USDPKR, USD/PKR and usd_to_pkr are prices
_NO_PRICE = (
    rf"(?<!{_CODES}[/_-])(?<!{_CODES}_to_)(?<!{_CODES} to )(?<!{_CODES} / )"
    r"(?<!(?i:usdt)[/_-])(?<!(?i:usdt) to )"
)
_RATE = re.compile(rf"(?<!\d)1 ?{_CODES}T? ?[=\u2248] ?\Z")  # 1 USD = 278.5 PKR
_WORDS = re.compile(
    rf"(?P<before>{_BEGIN}Rs(?![A-Za-z_])\.?|[\u20a8\u20b9]|\\u20a8|\\u20b9)"
    # Written so, it can also be RS-485, RS256, main.rs:42 or rs = 1.5.
    rf"|(?P<small>{_BEGIN}(?<!\.)(?:rs|RS)(?![A-Za-z_])\.?)"
    rf"|(?P<either>{_BEGIN}{_NO_PRICE}(?i:pkr)(?![A-Za-z_]))"
    rf"|(?P<after>{_BEGIN}(?i:rupees?)(?![A-Za-z_]))"
    # In a program or in its output: pnl_pkr, lossRs, PKR_NET.
    rf"|(?P<name>{_NO_PRICE}(?:(?<![A-Za-z0-9])(?i:pkr|rupees?)|(?<=_)(?i:rs)"
    r"|(?<=[a-z0-9])(?:Rs|RS|Pkr|PKR|Rupees?))(?![a-z])\w{0,40}+)"
)
#: Names of something else: pkr_trades, PKR_RATE.
_NOT_MONEY = re.compile(
    rf"(?i)(?:trades?|count|ids?|rates?|days|points|pts|pct|percent|ratio|per_?{_CODES}t?)\Z"
)
_HOW_MANY = re.compile(r"(?i)\bhow (?:many|often|long)\b")
_NOTHING = rf"(?:[*_`\"']|\\(?=[\\\"'`])|</?(?:b|i|u|s|em|strong|code|span)>|{_COLOUR})"
_BAR = "[|\u2502\u2503]"
_FRONT = re.compile(
    rf"(?:(?<![\w.+\u2212-])(?<!\d[:/])|(?<=[A-Za-z][-+\u2212])|(?<=\\[nrt])|(?<=[\d\[;]m)|(?={MARK}))"
    rf"(?P<amount>{_AMOUNT})"
    rf"(?:(?P<gap>(?:{_NOTHING}|\)){{0,6}}{_B}{{0,2}}{_NOTHING}{{0,4}}\(?)"
    rf"|{_NOTHING}{{0,4}}(?:{_B}{{0,20}}(?:{_BAR}|[,;]){_B}{{0,20}}|{_B}{{2,20}}){_NOTHING}{{0,4}})\Z"
)
_CELL_ENDS = re.compile(rf"{_NOTHING}{{0,4}}{_B}{{0,20}}(?:{_BAR}|[,;\r\n]|\\n|\Z)")
_YEAR = re.compile(rf"{_MONTH}(?: \d\d?(?:st|nd|rd|th)?,?)? \Z")
_BEHIND = re.compile(
    rf"(?P<gap>(?:{_B}{{1,120}}+|:{_B}?(?:float|int|Decimal){_B}?=|{_NOTHING}|{_BAR}"
    rf"|(?!{MARK})[:=(\[)\]~\u2248<>\u2192\u2014]|(?<=[\"'`]),{_B}?|,(?=[-+\u2212]?\d|{MARK})"
    rf"|,{_B}(?=[-+\u2212]\d|{MARK})"
    r"|(?:np\.\w{1,10}|Decimal|float|int|Field)\((?:default=)?){0,24}+"
    rf"(?:(?>{_DATE}(?:[ T]{_DATE})?)\)?{_B}{{0,3}}[:,=]?{_B}{{0,3}})?)"
    rf"(?P<amount>{_AMOUNT})(?![A-Za-z]|_\w|\.?\d|{_B}?%)"
)
_LIST = re.compile(
    rf"(?P<gap>{_NOTHING}{{0,3}}{_B}?[:=]{_B}?)"
    r"\[(?P<amount>(?:[-+\d.,_eE \t\r\n]|None|null|[Nn]a[Nn]){1,20000}+)\]"
)
_BLANKS = re.compile(rf"{_NOTHING}{{0,4}}{_B}{{0,120}}{_NOTHING}{{0,4}}")
_CLOSE = re.compile(rf"{_NOTHING}{{0,4}}{_B}?{_NOTHING}{{0,4}},?")
_LABEL = re.compile(rf"\){_NOTHING}{{0,4}}{_B}{{0,2}}[:=].*", re.DOTALL)
_COLON = re.compile(rf"(?:{_NOTHING}|{_B}|[:=)]){{1,24}}")
_INDEX = re.compile(r"[\"'\]]{0,3}\[.*", re.DOTALL)
_SIGNED = re.compile(_SIGN)
_IS_LARGE = re.compile(rf"{MARK}|{_LARGE}")
_POINTS = rf"{_SIGN}?{_DIGITS}{_B}?(?i:points?|pts?|ticks?)(?![A-Za-z])"
_COUNT = re.compile(rf"{_POINTS}|{_SIGN}?\d{{1,3}}(?:\.\d+)?{_B}?{_OTHER}")
_COUNT_OF_MANY = re.compile(rf"{_POINTS}|{_SIGN}?\d{{1,3}}(?:\.\d+)?{_B}?{_MANY}(?![A-Za-z])")
_ZERO = re.compile(r"[-+]?0(?:\.0*)?")
_FORMAT = re.compile(
    r"[\"']?:(?:[<>^=][-+ ]?\d|[-+ ]?\d{0,3}(?:,(?:\.\d+)?[a-z%]?|\.\d+[a-z%]|[a-z%])\})"
)
_GLUED = re.compile(r"\d[kK]?\Z")
_FIRST = re.compile(rf"\s*(?P<amount>{_AMOUNT})(?=\s*(?:\(|\Z))")
_MAYBE = re.compile(r"(?i:rs|pkr|rupee|\\u20[ab])|[\u20a8\u20b9]")


def without(text: str) -> str:
    """``text`` with :data:`MARK` in the place of each amount."""
    if not _MAYBE.search(text):
        return text
    done, parts = 0, []
    for start, end in sorted(set(_amounts(text))):
        if start >= done:  # else two words share the amount, as in "Rs 5,000 PKR"
            parts += [text[done:start], MARK]
        done = max(done, end)
    return "".join([*parts, text[done:]])


def tells(name: str) -> bool:
    """Whether a number under this name is an amount. The name can also be a question."""
    word = _WORDS.search(name)
    if word is None or word.lastgroup == "small" or _HOW_MANY.search(name):
        return False
    return not _NOT_MONEY.search(word[0])


def without_first(text: str) -> str:
    """The same for a text under such a name, which begins with its amount: "-5,000 (-2.5%)"."""
    found = _FIRST.match(text)
    if found is None or _ZERO.fullmatch(found["amount"]):
        return without(text)
    return text[: found.start("amount")] + MARK + without(text[found.end("amount") :])


def _amounts(text: str) -> Iterator[tuple[int, int]]:
    """Where the amounts of ``text`` stand: for each word the number that belongs to it."""
    before = 0
    for word in _WORDS.finditer(text):
        for found in _beside(text, word, before):
            if found:
                yield found.span("amount")
        before = word.end()


def _beside(
    text: str, word: re.Match[str], floor: int
) -> tuple[re.Match[str] | None, re.Match[str] | None]:
    """The amount in front of a word and the one behind it. As a rule it has only one. ``floor``:
    where the word before it ends, for what stands in front of that one is not its own."""
    kind, behind = word.lastgroup, _behind(text, word)
    if kind == "name":
        return None, behind
    begin = behind.start("amount") if behind else 0
    if kind == "before" and behind and _BLANKS.fullmatch(behind["gap"]):
        if not _COUNT.match(text, begin):
            return None, behind  # "14.5 Rs 2,900"
    front = _in_front(text, word, floor)
    if not behind:
        return front, None
    if front and _COUNT.match(text, begin):
        return front, None  # "5000 Rs 3 trades"
    gap = behind["gap"]
    if not front:  # "in PKR 14 points", "in Rs (3 trades)", but not "a Rs 500 trade"
        counts = kind != "before" or not _BLANKS.fullmatch(gap)
        return None, None if counts and _COUNT_OF_MANY.match(text, begin) else behind
    if front["gap"] is None:
        pass  # a cell with "PKR" between two others: "| 14.5 | PKR | -2,900 |"
    elif front["gap"].endswith("(") and _LABEL.fullmatch(gap):
        return None, behind  # "SL 4,201 (PKR): -2,860"
    elif kind == "after" or not (_CLOSE.fullmatch(gap) or _COLON.fullmatch(gap)):
        return front, None  # "5,000 rupees = 40 points"
    elif kind != "either":
        return (None, behind) if _CLOSE.fullmatch(gap) else (front, None)
    return _the_likely_one(front, behind)


def _the_likely_one(
    front: re.Match[str], behind: re.Match[str]
) -> tuple[re.Match[str] | None, re.Match[str] | None]:
    """In "3 PKR 5,000" and "5,000 PKR 3 of 7" it is the large number, in "14.5 | PKR | +50" the
    one with a sign. When nothing tells, both go."""
    either = [bool(_IS_LARGE.match(n["amount"])) for n in (front, behind)]
    if either == [False, False]:
        either = [bool(_SIGNED.match(n["amount"])) for n in (front, behind)]
    if either[0] == either[1]:
        return front, behind
    return (front, None) if either[0] else (None, behind)


def _in_front(text: str, word: re.Match[str], floor: int) -> re.Match[str] | None:
    """The number in front of a word: right beside it, or alone in the cell of a table before the
    one in which the word stands alone."""
    begin, end = word.span()
    near = text[max(floor, begin - 30) : begin]
    if MARK not in near and not any(c.isdigit() for c in near):
        return None
    found, after = _FRONT.search(text, max(floor, begin - 90), begin), text[end : end + 1]
    if found is None:
        return None
    start = found.start("amount")
    if found["amount"][:2] in ("19", "20") and _YEAR.search(text, max(0, start - 20), start):
        return None  # "28 Dec 2026 PKR 5,000"
    if _RATE.search(text, max(0, start - 12), start):
        return None
    gap = found["gap"]
    if gap is None:
        return found if _CELL_ENDS.match(text, end) else None
    if gap.endswith("("):  # "5,000 (PKR)", but not "SL 4,201 (Rs 2,860)"
        return found if after == ")" else None
    return None if gap == "" and after.isalnum() else found  # "7Rs77" in an id


def _behind(text: str, word: re.Match[str]) -> re.Match[str] | None:
    """The number behind a word, if it is an amount."""
    kind, (begin, end) = word.lastgroup, word.span()
    if kind == "name" and _NOT_MONEY.search(word[0]):
        return None
    numbers = None if kind == "small" else _LIST.match(text, end)
    if numbers and re.search("[1-9]", numbers["amount"]):
        return numbers
    found = _BEHIND.match(text, end)
    if found is None or _ZERO.fullmatch(found["amount"]) or _FORMAT.match(text, end):
        return None
    gap = found["gap"]
    if _INDEX.fullmatch(gap):  # pnl_pkr[-1], df["PKR"][-5:]
        return None
    if kind == "small":
        its = gap in (" ", "  ") or (gap == "" and word[0][-1] == ".")
        its = its or (gap == "" and word[0] == "rs" and bool(_IS_LARGE.match(found["amount"])))
        its = its or (gap[:1] == ")" and text[max(0, begin - 1) : begin] == "(")  # "(rs): 5"
    else:  # not round(pnl_pkr,2) or round(df["pnl_pkr"],2), but ("PKR",-900)
        closed = text[found.end() : found.end() + 1] == ")"
        its = not (closed and (gap == "," or gap.endswith("],")))
    # "4aRs7+x" is a part of an id.
    return (
        None
        if gap == "" and _GLUED.search(text, max(0, begin - 2), begin)
        else found
        if its
        else None
    )
