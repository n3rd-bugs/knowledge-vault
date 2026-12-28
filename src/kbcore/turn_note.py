"""kbcore.turn_note — what a turn of Claude brought, in one line for the owner's phone.

When Claude has finished, the session hook of that machine sends a push that names the session.
With ``KB_TURN_NOTE_MODELS`` set, the hook asks here first (:mod:`kbrest.turn_note`): a local model
reads Claude's last message and says in one line what came out, and in a second one what Claude
asks, if it asks something.

A PHONE NOTE IS BELIEVED WITHOUT A LOOK AT THE SCREEN, so neither line is taken as the model gives
it (measured on 55 real messages, 2026-12-25):

- What Claude asks is a sentence of its message, word for word, or nothing. Left to themselves the
  models ask on their own: "Do you want more detail?".
- What came out may be put in other words, but most of them have to stand in the message, and every
  number does. A small model gave the example of the prompt as the result of 16 messages. A "not"
  that is lost on the way passes; to refuse a result whose nearest sentence has one more or less
  costs one right note in six, and none of the 115 of gemma4 was wrong like that.

What fails that, and every message that no model reads in time, gets its own first sentence. Without
a model its last sentence is the question if it ends like one.

A locked phone shows the note as well. So a line with a login in it says only that. The filter for
secrets knows them by their form; this one also reads "the password is horsebattery".

THE NIGHTLY PASS HAS THE CARD FOR HALF OF THE DAY, and the card holds one model. So a model of the
list that is loaded already is taken before the first one, and where another one works the note does
without: a change there and back costs the pass more than a minute. A note that waits in the queue
too long takes itself out of it.

Nothing of it is kept: neither the message nor the note is stored or logged. Secrets are taken out
before the model reads it.
"""

from __future__ import annotations

import contextlib
import difflib
import json
import logging
import re
import threading
import time
import unicodedata
from collections.abc import Iterator
from typing import Any

import httpx

from kbcore import llm_caps, tool_calls, typed_login, unicode_safe
from kbcore.config import settings
from kbcore.db import NIGHTLY_KEY, connect, fail_fast, lock_is_held
from kbcore.scrub import scrub

logger = logging.getLogger("kbcore.turn_note")

ASKS = "Asks: "
#: In place of a line with a login in it, and of a question that no phone can show.
LOGIN, LOOK = "(holds a login: see the session)", "(see the session)"
#: Stands where code or a table was taken out, or the middle of a long message.
GAP = "[...]"
#: Stands in the numbers of ``kb tools``; an error there is a note without a model.
COUNTED = "turn_note"
#: What a phone shows of a line without a tap on it.
LINE_MAX = 140
#: Of a long message the model reads the beginning, where the result stands, and the end, where a
#: question does.
HEAD, TAIL = 1_900, 1_200
#: Whatever is longer is cut before anything looks at it. No last message is.
MESSAGE_MAX = 60_000
REPLY_TOKENS = 160
#: This share of the words of a result stands in the message, or it is not its result. A single
#: one ("All done.") says less than the first sentence.
OWN_WORDS, WORDS_MIN = 0.5, 2
#: So much alike are a sentence and a copy of it with a slip in it, and a statement and its copy
#: with a question mark: "Continue?" was not copied from "I will continue when it is done."
COPIED, COPIED_AND_ASKED = 0.8, 0.9
#: What is compared of a sentence, and looked at for the phone. Two of 1,000 times the same letter
#: take seconds.
COMPARED = 300
#: A first sentence as short as "Yes." says nothing without the next one.
SHORT = 30

SYSTEM = (
    "You turn the last message of a coding assistant into one short note for its user's phone. "
    "The user was away and wants to know at a glance what came out, and whether the assistant "
    "waits for them.\n"
    'Reply with JSON: {"result": "...", "question": "..."}\n'
    "result: what came out, at most 14 words. Name the thing itself, as the message does. If "
    "something failed, is broken or is still missing, say that first. What is planned, still "
    "running or waits for an answer is not done, so do not write it as done.\n"
    "question: the one sentence in which the assistant asks the user to decide, answer or do "
    "something now, copied word for word from the message, with or without a question mark. "
    '"" if there is none, and most messages have none. An offer ("tell me if you want more") is '
    "not such a sentence, and neither is a question to somebody else or what the assistant will "
    "do by itself.\n"
    "Use only what the message says. Copy names, numbers and dates exactly. No markdown."
)
_EXAMPLES = (
    (
        "**Login fixed.** The session cookie was dropped behind the proxy; 212 tests pass.\n\n"
        "The old cookie stays valid until Friday. Shall I deploy this today or wait for the "
        "weekend?",
        "Login fixed: the cookie was dropped behind the proxy; 212 tests pass",
        "Shall I deploy this today or wait for the weekend?",
    ),
    (
        "The import still fails: 14 of 3,020 rows have no date, so I stopped before writing "
        "anything. I am checking the export of the old system now and will continue when it is "
        "done. Let me know if you want more detail.",
        "Import still fails: 14 of 3,020 rows have no date, nothing written",
        "",
    ),
)
_SCHEMA = {
    "type": "object",
    "properties": {"result": {"type": "string"}, "question": {"type": "string"}},
    "required": ["result", "question"],
}
_CODE = re.compile(r"(?<!`)(`{3,}+).*?(?:\1|\Z)", re.DOTALL)
#: `build/*` and `_line`: in there no sign is a mark.
_INLINE = re.compile(r"(?<!`)(`++)(.+?)(?<!`)\1(?!`)")
_KEPT = {"*": "\ue000", "_": "\ue001"}
_LINK = re.compile(r"!?\[([^\]\n]{0,300})\]\([^)\n]{0,2000}\)")
_BULLET = re.compile(r"\A(?:#{1,6}|[-*+]|\d{1,3}[.)])\s+")
#: Not the star of 64*1024, 2 * 3, build/* or *.py, and not the line of a_name.
_MARKS = re.compile(
    r"`+|(?<![\w/*])\*++(?=[^\s./])|(?<=[^\s/*])\*++(?!\w)|(?<!\w)_+|(?<!_)_++(?!\w)"
)
_END = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][)\]\"'”’]))\s+(?=[^a-z\s])")
_NUMBER = re.compile(r"\d(?:[\d.,:]*\d)?")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_DATE = re.compile(r"\d{4}-\d\d-\d\d")
_WORD = re.compile(r"[a-z0-9]{4,}")
_BETWEEN = re.compile(r"[^a-z0-9]+")
#: "You don't need to do anything right now." is no question, though a model once took it for one.
_NO_ASK = re.compile(
    r"\b(?:you (?:do not|don['\u2019]t) (?:need|have) to|nothing (?:else )?(?:is )?needed"
    r"|no (?:action|answer|decision) (?:is )?needed)\b(?!.*(?:\?|\bbut\b))",
    re.IGNORECASE,
)
#: What stands on the phone for a sign that says something. An accent and a picture may go.
_ASCII = str.maketrans(
    dict.fromkeys("\u2010\u2011–—\u2015−·•", "-")
    | dict.fromkeys("‘’‚′", "'")
    | dict.fromkeys("“”„″«»", '"')
    | dict.fromkeys("✓✔✅☑", "ok")
    | dict.fromkeys("✗✘❌✖", "failed")
    | {"…": "...", "→": "->", "←": "<-", "↔": "<->", "⇒": "=>", "↑": "up", "↓": "down"}
    | {"≥": ">=", "≤": "<=", "≠": "!=", "≈": "~", "±": "+/-", "×": "x", "÷": "/", "\u2044": "/"}
    | {"€": "EUR", "£": "GBP", "₹": "Rs", "‰": " per 1000", "°": " deg", "µ": "u", "\u03bc": "u"}
    | {"\u03a9": "Ohm", "\u0394": "delta", "δ": "delta", "π": "pi", "σ": "sigma", "λ": "lambda"}
    | {"\u03b1": "alpha", "β": "beta", "ε": "epsilon", "η": "eta", "θ": "theta", "τ": "tau"}
    | {"ß": "ss", "ł": "l", "Ł": "L", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ı": "i"}
    | {"æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE"}
)
#: m², 10⁻³ and 2½ would read m2, 103 and 21/2.
_POWER = re.compile(r"(?<=\w)[¹²³⁰\u2074-\u207b]+")
_FRACTION = re.compile(r"[¼-¾\u2150-\u215e]")
#: In front of a sentence a tick is an ornament. A cross is not.
_TICKS = " ✓✔✅☑\ufe0f"
#: Letters, numbers, signs of mathematics and money.
_SAYS = {"Lu", "Ll", "Lt", "Lm", "Lo", "Nd", "Nl", "No", "Sm", "Sc"}
#: So many notes wait for the model at most: each one holds a thread of the server.
_places = threading.BoundedSemaphore(4)
_one_at_a_time = threading.Lock()


class _Busy(Exception):
    """No model is free for a note."""


def lines(message: str) -> list[str]:
    """What came out, and what Claude asks if it asks something. Empty while the feature is off and
    for a message without words. Never raises, and never waits longer than the setting says."""
    if not settings.turn_note_models:
        return []
    if len(message) > MESSAGE_MAX:  # not in the middle of a word: it may be a key
        message = message[:MESSAGE_MAX].rpartition(" ")[0]
    text = scrub(unicode_safe.clean(message))[0].strip()
    pieces = _pieces(text)
    said = [piece for piece in pieces if piece != GAP]
    if not said:
        return []
    written = _written(text)
    tool_calls.note(COUNTED, failed=written is None)
    result, question = written or ("", said[-1] if said[-1].endswith("?") else "")
    first = shown(_unmarked(result)) or shown(_opening(pieces))
    asks = question and (shown(question, ASKS) or ASKS + LOOK)
    return [line for line in (first, asks) if line]


def sentences(text: str) -> list[str]:
    """The sentences of a message without code, tables and the marks of Markdown."""
    return [piece for piece in _pieces(text) if piece != GAP]


def _pieces(text: str) -> list[str]:
    """The same, with GAP where code or a table stood."""
    found: list[str] = []
    for raw in _LINK.sub(r"\1", _CODE.sub(f"\n{GAP}\n", text)).splitlines():
        line = raw.strip()
        if line == GAP or line.startswith("|"):
            found += [GAP] if found[-1:] != [GAP] else []
        elif any(c.isalnum() for c in line):
            line = _unmarked(_BULLET.sub("", line)).strip()
            found += [s for part in _END.split(line) if len(s := part.strip()) > 1]
    return found


def _unmarked(line: str) -> str:
    """Without the marks of Markdown. The name of a file keeps its stars and lines."""
    line = _INLINE.sub(lambda m: m[2].translate(str.maketrans(_KEPT)), line)
    line = _MARKS.sub("", line)
    return line.translate(str.maketrans({kept: sign for sign, kept in _KEPT.items()}))


def _opening(pieces: list[str]) -> str:
    """The first sentence, and behind it the next one while it says nothing alone: "Yes.", or
    "The deploy failed with this error:" in front of a list. What was left out between them is
    marked: the next sentence is not what the error said."""
    text, more = "", 2
    for piece in pieces:
        if not text:
            text = piece if piece != GAP else ""
        elif not more or (len(text) >= SHORT and not text.endswith((":", GAP))):
            break
        elif piece == GAP:
            text += f" {GAP}"
        else:
            text = f"{text}{'' if text[-1] in '.!?:]' else ':'} {piece}"
            more -= 1
    return text


def _written(text: str) -> tuple[str, str] | None:
    """Both lines as a model sees them, checked against the message; None without an answer. The
    result is empty where the first sentence says it better."""
    until = time.monotonic() + settings.kb_turn_note_seconds
    seen = _shortened(text)
    try:
        with _turn():
            reply = _ask(seen, until)
        result, asked = str(reply["result"]), _sentence_of(str(reply["question"]), sentences(seen))
        return result if _of(result, text) else "", "" if _NO_ASK.search(asked) else asked
    except _Busy as e:
        logger.info("a turn note goes without a model: %s", e)
    except Exception as e:  # noqa: BLE001 — the push goes out in any case
        logger.warning("a turn note goes without a model (%s)", type(e).__name__)
    return None


@contextlib.contextmanager
def _turn() -> Iterator[None]:
    """One note at a time asks the model. A few may wait for that, half of their time."""
    if not _places.acquire(blocking=False):
        raise _Busy("too many are waiting")
    try:
        if not _one_at_a_time.acquire(timeout=settings.kb_turn_note_seconds / 2):
            raise _Busy("others are before it")
        try:
            yield
        finally:
            _one_at_a_time.release()
    finally:
        _places.release()


def _shortened(text: str) -> str:
    """What the model reads of a message: a long one without its code, which would take the place
    of the question behind it, and if need be without its middle, in whole lines."""
    if len(text) > HEAD + TAIL:
        text = _CODE.sub(GAP, text)
    if len(text) <= HEAD + TAIL:
        return text
    head, tail = text[:HEAD], text[-TAIL:]
    head, tail = head.rpartition("\n")[0] or head, tail.partition("\n")[2] or tail
    return f"{head}\n{GAP}\n{tail}"


def _of(result: str, text: str) -> bool:
    """Whether this is a result of this message: its numbers and most of its words stand there. A
    number counts as a whole, with or without the commas of its thousands: 2026-12-25, 12:15 and
    v2.3.1 hold no 25, no 15 and no 3. A word counts by its beginning, because "fails" may have
    become "failed"."""
    words = _WORD.findall(result.lower())
    if len(words) < WORDS_MIN or not set(_DATE.findall(result)) <= set(_DATE.findall(text)):
        return False
    plain = _THOUSANDS.sub("", _DATE.sub(" ", text))
    for number in _NUMBER.findall(_THOUSANDS.sub("", _DATE.sub(" ", result))):
        before, behind = (".,:", r"(?![.,:]\d)") if number.isdigit() else (".,", "")
        if not re.search(rf"(?<!\d)(?<!\d[{before}]){re.escape(number)}(?!\d){behind}", plain):
            return False
    known = {w[:5] for w in _WORD.findall(text.lower())}
    return sum(w[:5] in known for w in words) >= OWN_WORDS * len(words)


def _seat(client: httpx.Client) -> tuple[str, bool]:
    """The model to ask, and whether it is loaded: one of the list that is, or else its first."""
    models = settings.turn_note_models
    limit = min(3.0, settings.kb_turn_note_seconds)
    response = client.get(f"{settings.ollama_url}/api/ps", timeout=limit)
    response.raise_for_status()
    loaded = [str(m["name"]) for m in response.json()["models"]]
    if mine := next((m for m in models if m in loaded), ""):
        return mine, True
    embedder = settings.kb_embed_model.partition(":")[0]
    if others := [m for m in loaded if m.partition(":")[0] != embedder]:
        raise _Busy(f"{others[0]} has the card")
    if _pass_is_running():
        # Between two of its models none is loaded for some seconds. A request for ours would
        # then stand first in the queue of Ollama and hold up the pass (kbcore.llm_slot).
        raise _Busy("the nightly pass is changing its model")
    return models[0], False


def _pass_is_running() -> bool:
    with fail_fast(), connect() as conn:
        return lock_is_held(conn, NIGHTLY_KEY)


def _ask(text: str, until: float) -> dict[str, Any]:
    """One question to a model. When the time is over the connection is closed. The request then
    leaves the queue of Ollama, but not if it stands first there and waits for another model to
    go: so :func:`_seat` names one that is not loaded only when nobody else needs the card."""
    talk = [{"role": "system", "content": SYSTEM}]
    for message, result, question in _EXAMPLES:
        answer = json.dumps({"result": result, "question": question})
        talk += [{"role": "user", "content": message}, {"role": "assistant", "content": answer}]
    with httpx.Client(timeout=httpx.Timeout(5.0)) as client:
        model, loaded = _seat(client)
        payload = {
            "model": model,
            "messages": [*talk, {"role": "user", "content": text}],
            "stream": False,
            "think": False,
            "format": _SCHEMA,
            # The window of the pass, and nothing else that is an option of the runner: with
            # another one Ollama would load the same model again.
            "options": llm_caps.options(REPLY_TOKENS, temperature=0),
        }
        if not loaded:  # else it would stay, even if somebody waits for it to go
            payload["keep_alive"] = settings.kb_llm_keep_alive
        left = max(1.0, until - time.monotonic())
        response = client.post(f"{settings.ollama_url}/api/chat", json=payload, timeout=left)
        response.raise_for_status()
        return json.loads(response.json()["message"]["content"])


def _flat(text: str) -> str:
    return _BETWEEN.sub(" ", text.lower()).strip()


def _sentence_of(copy: str, said: list[str]) -> str:
    """What ``copy`` was copied from, as Claude wrote it, or nothing: a sentence, or a question
    with what the model has put before it if one line holds that."""
    flats = [_flat(sentence) for sentence in said]
    exact = dict(zip(flats, said, strict=True))
    found: list[tuple[str, str]] = []
    for part in sentences(copy)[:5]:
        flat = _flat(part)
        if sentence := exact.get(flat) or _alike(flat[:COMPARED], "?" in part, exact):
            found.append((part, sentence))
    while found and "?" in copy and "?" not in found[-1][0]:
        found.pop()
    shown = list(dict.fromkeys(sentence for _, sentence in found))
    if len(whole := " ".join(shown)) <= LINE_MAX - len(ASKS):
        return whole
    return shown[-1 if "?" in copy else 0]


def _alike(copied: str, asked: bool, said: dict[str, str]) -> str:
    """The sentence that was copied with a slip in it, or only a piece of it, or it and more."""
    matcher = difflib.SequenceMatcher(None, b=copied, autojunk=False)
    best, score = "", 0.0
    for flat, sentence in said.items():
        flat, question = flat[:COMPARED], "?" in sentence
        least = COPIED if question or not asked else COPIED_AND_ASKED
        short, long = sorted((copied, flat), key=len)
        if question == asked and len(short) >= (4 if question else 12) and short in long:
            least = 0.0
        matcher.set_seq1(flat)
        least = max(least, score)
        if matcher.quick_ratio() >= least and (ratio := matcher.ratio()) >= least:
            best, score = sentence, ratio
    return best


def shown(text: str, head: str = "") -> str:
    """The line with ``text``, or that there is a login in it. Empty where no phone can show it."""
    text = text[:COMPARED]
    if typed_login.without_logins("", "", text) != text:
        return head + LOGIN
    return _line(text, head)


def _line(text: str, head: str = "") -> str:
    """``text`` on one line of plain ASCII, cut at a word. Windows spoils any other character on
    its way to the push server, which then refuses the whole push (KB 12885). Nothing where a
    letter or a sign would be lost that says something: what is left may say the opposite."""
    text = _FRACTION.sub(r" \g<0>", text.lstrip(_TICKS))
    text = _POWER.sub(lambda m: "^" + unicodedata.normalize("NFKD", m[0]), text)
    plain = unicodedata.normalize("NFKD", text.translate(_ASCII)).translate(_ASCII)
    if any(unicodedata.category(c) in _SAYS or c == "\u0338" for c in plain if not c.isascii()):
        return ""
    plain = " ".join(plain.encode("ascii", "ignore").decode("ascii").split())
    if not any(c.isalnum() for c in plain):
        return ""
    if len(plain) > (most := LINE_MAX - len(head)):
        part = plain[: most - 3]
        blank = part.rfind(" ", most // 2)
        plain = part[: blank if blank > 0 else None].rstrip(" ,;:-") + "..."
    return head + plain
