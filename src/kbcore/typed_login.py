"""kbcore.typed_login — hide logins in prompts and answers to question dialogs.

The general filter (:mod:`kbcore.scrub`) knows a credential by its form or by the word right
before it. In a dialog that word stands in the question, in its header or in an option, and what
was typed may be a plain word: "What is the password of the test box?" / "horsebattery".

Answers about software are full of the same words: the primary key, 5000 tokens, the code of the
hooks, a user that waits. So no word hides anything by itself. It takes the FORM of a login too,
and the more meanings a word has, the closer it must stand:

- The question asks for the login itself: then a short answer is one, whatever its form. If it asks
  for something else, "Which hash for the passwords?", its words do not count at all.
- ``password``, ``API key``, ``DB_PASS`` mean hardly anything else, and "encrypted" or "locked"
  say that one is needed. Such a word in the question is enough for a value anywhere in the
  answer; in an option, for one in a short answer.
- ``key``, ``log in``, ``unlock``: in the question of a short answer, or before the value.
- ``user``, ``account``, ``access``: there only what is written down like a login counts,
  ``acme / Xk4-...`` or "as acme with ...".
- A number needs a word for a PIN or for a lock, or stands right beside that word.
- A long random string needs no word at all.

Only the sentence with the login is replaced. The longer an answer is, the more decisions stand
in it, and hidden as a whole they would be lost.

What no rule can know: a plain word as a password where nothing speaks of one ("try marmalade").
The words are English and German; in a question in another language only the form tells.
"""

from __future__ import annotations

import re

from kbcore.login_question import asks_for_one, header_asks, plain, topic
from kbcore.login_words import (
    ABOUT,
    ANY,
    CLEAR,
    CLOSED,
    CODES,
    KEY,
    NAMES,
    OFTEN,
    PIN,
    PIN_ALONE,
    SECRET,
    B,
    E,
    find,
)

HIDDEN = "[REDACTED:answer]"
#: An answer of up to so many characters is about the question; a longer one has several topics.
_SHORT = 80
#: In a longer one so many characters may lie between a word and the value behind it.
_BEHIND = 60


# --- the forms --------------------------------------------------------------------------
#: What has a digit among letters and is no login: an address, a path, a file, a version, a date,
#: the name of a method (sha256), of a model (qwen3:14b), a graphics card (RTX4090), <a-place>.
#: Nor is an option or an assignment, if it is none of a login (SameSite=Lax, --format=raw), a
#: number with its unit (6-digit), the name of a variable ($DEPLOY_KEY), "yes, please!".
_PLAIN = (
    r"(?:-{0,2}(?![^\s=]{0,40}(?:key|pass|pw|psk|pin|code|token|secret|login|user|auth|cred|schl))"
    r"[a-z][\w-]{0,40}=[a-z_-]{1,40}|\d{1,4}-[a-z]{3,12}|(?-i:\$\{?[A-Z][A-Z0-9_]*\}?)"
    r"|(?:please|thanks?|never|again|first|instead|always|only|careful|anything|nothing|everything"
    r"|immediately|danke|bitte|niemals|nichts|genau|sofort|unbedingt)!)(?![\w!#$%&*+=-])"
)
_BRANCH = r"(?:(?:bug|hot)?fix|feat|feature|release|chore|docs)/"
_NO_VALUE = (
    r"(?!https?://|[~.]{0,2}/|v?\d+\.\d|\d{4}-\d\d|id_(?:rsa|dsa|ecdsa|ed25519)"
    rf"|{_PLAIN}"
    rf"|{_BRANCH}|(?:[\w.-]{{1,60}}/){{2}}|!(?:secret|include)\b|\d+/\w+\b|#[0-9a-f]{{3,8}}\b"
    r"|(?:ctrl|strg|alt|shift|cmd)\+|(?-i:AAAA[A-Z]3Nza)|[a-z_]{1,40}\([\w ,]{0,40}\)"
    r"|(?:sha|scram|aes|rsa|ed|base|hmac|oauth|uuid|utf|argon|blake|md|x|secp|hs|es|rs|tls|http/)"
    r"-?(?:sha-?)?\d|[a-z][\w.-]{1,30}:\d{1,3}(?:\.\d)?b\b|\w=\d"
    r"|(?-i:[A-Z]{2,5}-?\d{2,5}[A-Z]?|[A-Z]+(?:_[A-Z0-9]+)+)\b"
    r"|\S{0,60}\.(?:py|jsx?|tsx?|json|ya?ml|toml|md|txt|sh|sql|conf|env|log|csv|html|css|go|rs)\b"
    r"|(?-i:(?:[a-z0-9_-]{1,40}[.@]){1,5}[a-z]{2,10})(?::\d+)?(?=[/\s,;)]|\Z)"
    r"|(?-i:[a-z][a-z0-9_-]*@[a-z][a-z0-9-]*)(?![\w!#$%&*])"
    r"|\S{0,40}(?:\{\w+\}|<\w+>))"
)
#: Not right behind a word for a place: "on node-03", "write it to backup-2", "that of build-3".
_START = (
    r"(?<![^\s\"'`(\[=,;])(?<!\bin )(?<!\bon )(?<!\bat )(?<!\bto )(?<!\binto )(?<!\bfrom )"
    r"(?<!\bunder )(?<!\bof )"
)
#: What a password looks like and a word does not: six signs with a letter, and a digit or a
#: special sign that no sentence has inside or behind a word.
_VALUE = (
    rf"{_START}{_NO_VALUE}(?=[^\s=]{{0,40}}?[^\W\d_])"
    r"(?:(?=[^\s=]{0,40}?\d)\S{6,200}|(?=[^\s=]{0,40}?\d)\S{2,20}[!#$%&*?]\B"
    r"|(?=\S{0,40}[#$%&*^~+=!?][^\s,;.!?]|\S{4,40}!(?:\s*\Z))\S{6,200})"
)
#: Nor is one what names another thing, "job 48213", or counts something, "3600 seconds".
_NAMED = "".join(
    rf"(?<!\b{word} )"
    for word in "port job pid process query room line row issue ticket pr build version order page"
    " max at until".split()
)
_NO_UNIT = (
    r"(?! (?:ms|s|sec|seconds?|sekunden?|min|minutes?|minuten?|h|hours?|stunden?|days?|tage?n?"
    r"|[kmg]i?b|bytes?|bits?|px|mm|rows?|lines?|zeilen?|characters?|zeichen|tokens?|entries|items?"
    r"|users?|files?|times|per|pro)\b)"
)
#: A PIN or a code that a phone shows: 4711, 482913, 482 913, 47-11, 614-82-305, 1 9 8 7. Not
#: 8080:8080 or 12.5.
_NUMBER = (
    rf"(?<![\w.-])(?<!\d[:/ ]){_NAMED}"
    r"(?:\d{4,8}|\d{2,4}(?:[ -]\d{2,4}){1,3}|\d\d\.\d\d|\d(?: \d){3,5})"
    rf"(?![\w-]|[.:/]\d| \d){_NO_UNIT}"
)
_ENDS = r"(?=\W*(?:$|\n|[,.;]))"
_VALUES = find(_VALUE)
#: In a longer answer a year, a date, the mode of a file and `m=65536` are none.
_NUMBERS = find(
    rf"(?<![=#])(?!(?:(?:19|20)\d\d(?:-\d\d){{0,2}}|0[4-7][0-7]{{2}})(?![\d-])){_NUMBER}"
)
_TYPED_NUMBERS = find(rf"\b(?:type|enter|tap|dial|tippe|gib)\W{{1,3}}{_NUMBER}(?! as )")
#: How a password is written: "all lower case", "with the blanks". Said of nothing else.
_SPELLED = find(
    r"\b(?:(?:all |in )?(?:lower|upper) ?case|capital"
    r"|(?:with(?:out)?|no) (?:the |any )?(?:blanks|spaces)"
    r"|(?:klein|gro(?:ß|ss)|zusammen)geschrieben|ohne leerzeichen)\b"
)
#: name / value, name: value, "with value": how a login is written down.
_PAIRS = find(
    rf"(?:\S\s*[/:,]\s*|\b(?:with|using|mit|und|and|then|dann)\s+|^\S+\s+)({_VALUE}){_ENDS}"
    r"|(?<![\w/:])([\w.-]{2,30}:[a-z]{6,30})(?![\w:/.])"
)
#: "username/password", "with e-mail and password": the way to log in, not a login.
_METHOD = (
    r"(?:user(?:[ -]?name)?s?|names?|login|e-?mail|id|phone|benutzer(?:name)?|nutzername)"
    rf"(?:\s*[/:+]\s*| (?:and|with|und|mit) )(?:{CLEAR}|pins?)s?(?![\w-])"
)
#: The same where the question speaks of a login: then the value may be a plain word.
_NAME_AND_WORD = find(
    rf"(?!{_BRANCH}|https?:|{_METHOD})[\w.@+-]{{2,60}}\s*(?:/|:| mit | with )\s*[^\s/]{{5,60}}"
)
_TWO_WORDS = find(rf"(?<![\w/])(?!{_METHOD})[\w.@-]{{2,40}} / [^\s/,.;]{{5,40}}(?=[,.;]|\s*$)")
#: What is said OF a password: "it is generated by the installer". Whatever ends like a participle
#: says such a thing ("tumbleweed" does not), and so do these words.
_SAID = (
    r"(?:[^\W\d]{2,}[^\W\de]ed|about|actually|already|available|being|blank|broken|chosen|clearly"
    r"|different|either|exactly|forgotten|from|given|going|hidden|identical|incorrect|invalid|just"
    r"|longer|lower|mandatory|missing|mostly|often|older|part|probably|read|really|required|shorter"
    r"|shown|similar|split|taken|there|therefore|unavailable|unique|unknown|used|valid|visible|when"
    r"|where|with|without|written)(?![\w-])"
)
_GESAGT = (
    r"(?:(?-i:(?:ge|ver|be|er|ent|ab|an|auf|aus|ein|hinter|zu)[a-zäöüß]{3,}t|[a-zäöüß]+iert)"
    r"|abgelaufen|erforderlich|(?:un)?g(?:ü|ue)ltig|leer|notwendig|pflicht|vergeben|vergessen)"
    r"(?![\w-])"
)
#: "password authentication", "Passwort vergessen": not said with "is", and none either.
_ITS_USE = (
    rf"(?:{_SAID}|(?:[^\W\d]*(?<!sta)tions?|[^\W\d]+[^\W\dl]ing|afterwards?|arguments?|attempts?"
    r"|attributes?|clear-?text|complexity|databases?|everywhere|generators?|manually|recovery"
    r"|requests?|requirements?|responses?|security|separately|strength|themselves|together"
    r"|variables?|yourself)(?![\w-]))"
)
_NUTZUNG = rf"(?:{_GESAGT}|(?-i:[a-zäöüß]+(?:en|ern|eln))(?![\w-]))"
#: No name stands here: "the user's password", "username and password", "as a password".
_NO_NAME = (
    r"(?!(?:s|and|or|the|an?|his|her|its|their|your|my|our|new|old|own|name|must|can|may|will|has"
    r"|have|needs?|gets?|with|without|by|via|to|from|no|und|oder|das|sein|ihr|ein|kein|mit|ohne)\b)"
)
# In prompts "pass" alone can mean the nightly pass. Keep "pass: ..." and "pass=...".
_PASS = r"pass(?=\s*[:=])|(?P<bare_pass>pass)"
#: Forms that need nothing else. The value may be a plain word here.
_FORMS = (
    # "the password is horsebattery", "pw: acme / horsebattery", but not "the password is not ..."
    find(
        rf"(?:{SECRET}|{NAMES}|{B}(?:pwd?|passwd|psk|{_PASS}|creds?){E})"
        rf"(?:\s*[:=]\s*|{ABOUT}(?: \w{{1,8}}){{0,2}}? (?:is (?:still )?(?!{_SAID})"
        rf"|(?:ist|lautet) (?:(?:noch|immer noch) )?(?!{_GESAGT})))"
        r"(?!(?:not|never|only|the|an?|in|on|at|of|too|still|always|now|no|ok|fine|right|correct"
        r"|stored|kept|wrong|changed|set|reset|known|gone|random|empty|old|new|enough|optional"
        r"|needed|required|expired|nicht|nur|immer|im|der|die|das|egal|weg|neu|alt|falsch)\b"
        r"|!secret|[<${%])"
        r"(?=\S{0,60}\w)(?:\S{1,40}\s*/\s*)?[^\s/]{5,}"  # not the "=====" below "PASS"
    ),
    find(rf"(?:{SECRET}|{B}pwd?{E})[^.\n]{{0,60}}?\bset (?:it|that) to \S{{5,}}"),
    # "token abc-1!", "key is ...": these words have other meanings, so no plain word counts.
    find(
        rf"(?:{SECRET}|{NAMES}|{B}(?:pwd?|passwd|psk|{_PASS}|creds?|token|{KEY}|login){E})"
        r"(?:\s*[:=]\s*|\s+(?:is|ist|lautet)\s+|\s+)(?=\S{0,40}(?:[\d!$%&*#@]|\?\w))"
        rf"(?:\S{{1,40}}\s*/\s*)?{_NO_VALUE}[^\s/]{{5,}}"
    ),
    # "user acme pass horsebattery", "log in as root with changeme", "sign in with root / changeme"
    find(
        rf"{B}(?:users?|username|name|login|benutzer|as|als)\W{{1,3}}{_NO_NAME}\S{{1,40}}?\W{{1,3}}"
        r"(?:(?:and|with|und|mit) )?(?:pass(?:word|wort)?|pwd?|kennwort)\W{1,3}(?:is |ist )?\S{4,}"
    ),
    find(
        rf"\b(?:log|sign)[ -]?(?:in|on|into)(?: (?:with|as|using))+ (?!{_METHOD})\S{{1,40}}"
        r"(?:\s*/\s*| (?:with|and|using) )(?!(?:the|an?|your|my|our|ssh|this|that)\b)\S{4,}"
    ),
    find(
        rf"{B}(?:(?:password|{_PASS})\s+(?!{_ITS_USE})|(?:passwort|kennwort)\s+(?!{_NUTZUNG}))"
        rf"{ABOUT}(?!needed|required|please|anymore)[^\W\d]{{8,}}{_ENDS}"
        rf"|{B}pwd?\s+(?!{_ITS_USE}){ABOUT}[^\W\d]{{5,}}{_ENDS}"
    ),
    # "PIN 4711", "the code of the door is 4711", "4711 is the code"
    find(
        rf"(?:{PIN}|{NAMES})(?:'s|,|[^.\n]{{0,30}}?\b(?:is|ist|lautet|says|with|mit))?[\s:=#]*"
        rf"{_NUMBER}"
        rf"|{_NUMBER} (?:that(?:'?s| is) |is |ist )?(?:the |your |my |der |die |dein |mein )?"
        r"(?:pin|code|otp|puk|tan|unlock)\b"
    ),
    find(rf"{_VALUE}\W{{1,3}}(?:is|ist|as|als) (?:the |your |my |das |dein |mein )?(?:{CLEAR})"),
    # 7KQ2-M4XT-99AB; KRQW 2ZDF NB4G S5TP; six groups of six digits; "code abcd efgh ijkl mnop"
    re.compile(
        r"\b(?=[A-Z0-9-]{0,40}\d)(?=[A-Z0-9-]{0,40}[A-Z])(?:[A-Z0-9]{4,6}-){2,}[A-Z0-9]{4,6}\b"
    ),
    re.compile(r"\b(?=[A-Z0-9 ]{0,40}\d)(?=[A-Z0-9 ]{0,40}[A-Z])(?:[A-Z0-9]{4} ){3,}[A-Z0-9]{4}\b"),
    re.compile(r"\b(?:\d{6}-){5,}\d{6}\b"),
    find(
        rf"\b(?:code|password|passwort|key)\W{{1,3}}(?:is )?(?:[a-z]{{4}} ){{3}}[a-z]{{4}}{_ENDS}"
    ),
)
#: Forms without any word beside them. In a typed prompt these are nearly always a commit, a date or
#: the id in an address, so there only :data:`_FORMS` count.
_BARE = (
    # Random: both cases of letters and digits, or 32 hexadecimal digits, or 16 pairs of them. A
    # commit has 40, and the number of a disk has dashes.
    re.compile(
        rf"{_START}(?=\S{{0,60}}?[a-z])(?=\S{{0,60}}?[A-Z])(?=(?:\S{{0,30}}?\d){{2}})"
        r"(?!(?:\w+=)?[0-9a-f]{8}-[0-9a-f]{4}-|[\w.-]{0,60}/)(?=[\w+=-]{0,60}?[A-Za-z0-9]{12})"
        r"(?!AAAA)[A-Za-z0-9_+=-]{20,}(?![\w/.])"
    ),
    re.compile(
        r"(?<![\w/+=])(?=[\w/+]{0,39}[a-z])(?=[\w/+]{0,39}[A-Z])(?=(?:[\w/+]{0,30}?\d){3})"
        r"[\w/+]{40}(?![\w/+=])"
    ),
    re.compile(
        r"(?<!md5 )(?<!md5: )(?<![0-9a-f-])(?=[a-f]*[0-9])(?=[0-9]*[a-f])[0-9a-f]{32}(?![0-9a-f-])"
    ),
    find(r"\b(?:[0-9a-f]{2} ){15,}[0-9a-f]{2}\b"),
    # Letters of both cases, a digit and a special sign: Wx#9pl?Moon.
    re.compile(
        rf"{_START}(?=\S{{0,40}}?[a-z])(?=\S{{0,40}}?[A-Z])(?=\S{{0,40}}?\d)"
        r"(?=\S{0,40}?[!#$%&*?^~+@]\w)[^\s/()<>{}\[\]=,;:\"'`]{8,40}(?![\w/(=])"
    ),
    # Twelve words in a row without a small one between: what opens a wallet. The list that such
    # words come from has none of these, and hardly any sentence of that length does without them.
    re.compile(
        r"\b(?:(?!(?:the|and|for|with|from|not|but|are|was|has|its|der|die|das|und)\b)[a-z]{3,8} )"
        r"{11,}[a-z]{3,8}\b"
    ),
)
#: Groups that only a word nearby makes a code: 8fk2-q9xm-r4tz, qhzv mxta wplk ryfb, 5A 11 C7 ...
_GROUPS = find(
    rf"{_START}(?:(?=[a-z0-9-]{{0,40}}\d)(?:[a-z0-9]{{3,6}}-){{2,7}}[a-z0-9]{{3,6}}\b"
    # "only keep that part" has the same form as an app password, whose letters are random
    r"|(?<!\w )(?!(?:[a-z]{4} ){0,3}(?:that|this|with|will|does|only|just|have|from|them|then|they"
    r"|when|also|keep|make|take|some|both)\b)(?:[a-z]{4} ){3}[a-z]{4}\b(?! [a-z]{4}\b)"
    r"|(?:\d{4} ){2,}\d{4}\b"
    r"|(?:[0-9a-f]{2}[ :-]){7,}[0-9a-f]{2}\b)"
)

#: A name and a password on two lines.
_TWO_LINES = re.compile(r"[\w.@+-]{2,60}[^\S\n]*\n\s*(?![~/.]|\w+://)\S{5,60}")
#: Then the place where it is kept is no login: "in the vault of the office".
_A_PLACE = find(r"(?:it(?:'s| is) )?(?:in|on|at|from|under|see|ask|im|am|bei|unter|siehe)\b")
#: To a question about a password one word is enough, but not a path.
_ONE_WORD = re.compile(r"(?![~/.]|\w+://)\S{6,}")
#: "Which credentials shall I use?" / "acme horsebattery".
_FOR_A_PAIR = find(rf"credential|{B}creds?{E}|(?:login|zugangs|anmelde)[ -]?dat(?:a|en)")
_A_PAIR = re.compile(r"[\w.@-]{2,40},? \S{5,40}")
#: Biscuit2019: a name has small letters, and a sign before the number.
_WORD_AND_YEAR = re.compile(r"[A-Z][a-z]{3,20}\d{1,4}\W?")
_OF_A_PASSWORD = find(rf"(?:{SECRET}){ABOUT}")
#: "How many", "which port": the answer is a number and no PIN.
_A_QUANTITY = (
    r"\b(?:ports?|how (?:many|much|long|often|big|large)|limits?|sizes?|years?|counts?|timeouts?"
    r"|wie ?(?:viele?|lange|oft|gro(?:ß|ss)))\b"
)
_FOR_A_NUMBER = find(
    rf"\A(?![\s\S]*{_A_QUANTITY})[\s\S]*?"
    rf"(?:(?:{PIN}|{SECRET}|{CODES}|{B}login{E}){ABOUT}|{CLOSED}"
    rf"|{B}(?:sms|authenticator|combination){E})"
)
_NUMBER_ALONE = find(rf"\W*(?:(?:it|es)(?:'s| is| says| ist)?\W+)?{_NUMBER}.{{0,40}}")
#: What an app or a web page shows to be typed elsewhere: KTQWZR, WDJB-MJHT.
#: Not TOTP, SAML or AES-256.
_CODE_ALONE = re.compile(r"(?![A-Z]{2,5}(?:-?\d{2,5})?\Z)[A-Z0-9]{3,8}(?:[- ][A-Z0-9]{3,8}){0,5}")

_HAS_CLEAR, _HAS_OFTEN, _HAS_ANY, _HAS_CLOSED = map(find, (CLEAR, OFTEN, ANY, CLOSED))
_HAS_LOCK = find(rf"(?:{PIN_ALONE}|{CLEAR}){ABOUT}|{CLOSED}")
_OFFERS_ONE = find(rf"(?:{PIN_ALONE}|{CLEAR}){ABOUT}")
_HAS_QUANTITY = find(_A_QUANTITY)
_SPEAKS_OF_ONE = find(rf"{OFTEN}|{CLOSED}|{B}(?:keys?|tokens|pins?){E}")
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")


def speaks_of_a_login(text: str) -> bool:
    """Whether ``text`` holds a word for a credential, in whatever meaning."""
    return _SPEAKS_OF_ONE.search(text) is not None


def prompt(text: str) -> str:
    """What somebody typed to Claude, without the sentences that hold a login."""
    return without_logins("", "", text, prompt=True)


def without_logins(question: str, around: str, typed: str, *, prompt: bool = False) -> str:
    """``typed`` with ``[REDACTED:answer]`` for every sentence that holds a login. ``question``
    begins with its header; ``around`` holds what else Claude wrote in the dialog, by lines."""
    said = typed.strip()
    question = plain(question)
    short = len(said) <= _SHORT
    named = short and _HAS_ANY.search(question)
    question = topic(question)
    if said and short and _is_one(question, said):
        return HIDDEN
    spans = [
        m.span()
        for form in (_FORMS if prompt else _FORMS + _BARE)
        for m in form.finditer(typed)
        if not prompt or m.lastgroup != "bare_pass"
    ]
    closed = _HAS_CLEAR.search(question) or _HAS_CLOSED.search(question)
    if closed or (short and (_HAS_OFTEN.search(question) or _HAS_CLEAR.search(around))):
        spans += [m.span() for form in (_VALUES, _GROUPS) for m in form.finditer(typed)]
        if short and _SPELLED.search(typed):
            return HIDDEN
    else:
        spans += [m.span() for m in _VALUES.finditer(typed) if _before(_HAS_OFTEN, typed, m)]
    if named or _HAS_ANY.search(typed):
        pairs = _PAIRS.finditer(typed)
        spans += [m.span() for m in pairs if named or _before(_HAS_ANY, typed, m)]
    if _HAS_OFTEN.search(f"{question}\n{around}"):
        spans += [m.span() for m in _TWO_WORDS.finditer(typed)]
    counted = short and _HAS_QUANTITY.search(question)
    if not counted and (_HAS_LOCK.search(question) or _OFFERS_ONE.search(around)):
        spans += [m.span() for m in (_NUMBERS if short else _TYPED_NUMBERS).finditer(typed)]
    return _without(typed, sorted(spans)) if spans else typed


def _is_one(question: str, said: str) -> bool:
    """Whether a short answer is a login as a whole, by what the question asks for."""
    if (asks_for_one(question) or header_asks(question)) and not _A_PLACE.match(said):
        return True
    if _ONE_WORD.fullmatch(said) and _OF_A_PASSWORD.search(question):
        return True
    if _HAS_ANY.search(question) and any(
        form.fullmatch(said) for form in (_NAME_AND_WORD, _WORD_AND_YEAR, _TWO_LINES)
    ):
        return True
    if _FOR_A_PAIR.search(question) and _A_PAIR.fullmatch(said):
        return True
    number = _NUMBER_ALONE.fullmatch(said) or _CODE_ALONE.fullmatch(said)
    return number is not None and _FOR_A_NUMBER.search(question) is not None


def _before(word: re.Pattern[str], typed: str, hit: re.Match[str]) -> bool:
    return word.search(typed, max(0, hit.start() - _BEHIND), hit.start()) is not None


def _without(typed: str, spans: list[tuple[int, int]]) -> str:
    """``typed`` with the mark for each sentence in which one of the ``spans`` lies."""
    out, first, begin = [], 0, 0
    for end in (*(m.end() for m in _SENTENCE.finditer(typed)), len(typed)):
        while first < len(spans) and spans[first][1] <= begin:
            first += 1
        hidden = first < len(spans) and spans[first][0] < end
        out.append(f"{HIDDEN} " if hidden else typed[begin:end])
        begin = end
    return "".join(out).strip()
