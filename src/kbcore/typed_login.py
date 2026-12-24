"""kbcore.typed_login — a login that somebody types into a question dialog is not read.

The general filter (:mod:`kbcore.scrub`) knows a credential by its form or by the word right
before it. In a dialog that word stands in the question, in its header or in an option, and what
was typed may be a plain word: "What is the password of the test box?" / "horsebattery".

Answers about software are full of the same words: the primary key, 5000 tokens, the code of the
hooks, a user that waits. So no word hides anything by itself. It takes the FORM of a login too,
and the more meanings a word has, the closer it must stand:

- The question asks for the login itself: then a short answer is one, whatever its form.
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
"""

from __future__ import annotations

import re

HIDDEN = "[REDACTED:answer]"
#: An answer of up to so many characters is about the question; a longer one has several topics.
_SHORT = 80
#: In a longer one so many characters may lie between a word and the value behind it.
_BEHIND = 60


def _find(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


# --- the words --------------------------------------------------------------------------
# "_" ends a word here: DB_PASS and WEATHER_TOKEN hold one each.
_B, _E = r"(?<![^\W_])", r"(?![^\W_])"
#: Also as a part of a longer word: "WLAN-Passwort", "credentials".
_SECRET = (
    r"(?:pass|seed.?|recovery.?)(?:word|phrase|code)|secret(?!ar)|(?:api|auth).?key"
    r"|access.?token|credential|(?:pass|kenn)w(?:o|ö|oe)rt|geheimzahl"
    r"|(?:zugangs|anmelde|login)-?daten"
)
_CODES = (
    r"(?:one-?time|verification|security|access|recovery|backup|pairing|unlock|sms|app|device"
    r"|einmal|best(?:ä|ae)tigungs|zugangs|sicherheits|\d[ -]?digit)[ -]?codes?"
)
#: DB_PASS, botToken.
_NAMES = rf"_pass{_E}|(?-i:(?<=[a-z])(?:Token|Key|Pass|Pwd|Pin)(?![a-z]))"
_CLEAR = (
    rf"{_SECRET}|{_NAMES}|{_B}(?:pwd?|passwd|psk|puk|otp|2fa|passkeys?|creds?|token|{_CODES}){_E}"
)
#: Not the primary key of a table and not the one on a keyboard.
_KEY = (
    r"(?<!primary )(?<!foreign )(?<!unique )(?<!cache )(?<!sort )(?<!partition )(?<!slash )"
    r"(?<!escape )(?<!arrow )keys?(?! (?:on|column|fob|of the (?:table|row|map|index|cache))s?\b)"
)
_OFTEN = (
    rf"{_CLEAR}|schl(?:ü|ue)ssel|zugang|{_B}(?:store|key|rcon|become|sudo|root)[ _-]?pass{_E}"
    r"|\b(?:opens?|unlocks?) with\b"
    rf"|{_B}(?:{_KEY}|(?:log|sign)[ -]?(?:ins?|into|on)|unlock|bearer|anmeld\w+){_E}"
)
_ANY = (
    rf"{_OFTEN}|{_B}(?:users?|usernames?|accounts?|auth(?:enticat\w+)?|access|ssh|connect|reach"
    rf"|get into|wi-?fi|wlan|guests?|benutzer\w*|konto|\w{{1,20}}konto|melde|root|admin){_E}"
)
#: That something is closed says as clearly as a word for it that a login is asked for.
_CLOSED = (
    rf"{_B}(?:encrypted|locked|unlock\w*|disarm|second factor|two-?factor|child lock"
    r"|sign(?:s|ed)? in|log(?:s|ged)? in"
    r"|(?:refuse|ask|want)[sd]?(?: for)? (?:the|a|my) (?:login|sign-?in|sign-?on)"
    r"|entsperr\w*|gesperrt\w*|verschl(?:ü|ue)ssel\w*|anmeld\w+|entsch(?:ä|ae)rf\w*|paired)"
    rf"{_E}"
)
#: "Which error code?" / "4001" is no PIN, nor is it one that a file shall pin.
_NO_PIN = "".join(
    f"(?<!{word} )"
    for word in "error exit status return result response http country area zip postal".split()
)
_PIN_ALONE = (
    r"(?:\b(?:pincode|puk|otp|2fa|tan|unlock)|(?-i:\bPIN(?:-?[Cc]ode)?)|\bpin(?=\W{0,3}\d{4})"
    rf"|(?:\A|\b(?:the|its|your|my|an?|new|old|die|der|den|deine?|meine?) |[,;:.] ?)pin){_E}"
    r"(?!\s*\d{1,2}\b)"
)
_PIN = rf"(?:{_PIN_ALONE}|{_B}{_NO_PIN}code{_E})"
#: Behind such a word these say that it is about logins and is none: "password policy".
_ABOUT = (
    r"(?![ -]?(?:\w+ )?(?:managers?|polic\w+|rules?|hash\w*|scan\w*|pages?|fields?|forms?|files?"
    r"|prompts?|resets?|changes?|checks?|length|limits?|budget|stores?|vaults?|button|methods?"
    r"|formats?|types?|drives?|bugs?|errors?|shall drive)\b)"
)

# --- the forms --------------------------------------------------------------------------
#: What has a digit among letters and is no login: an address, a path, a file, a version, a date,
#: the name of a method (sha256), of a model (qwen3:14b), a graphics card (RTX4090), <a-place>.
_BRANCH = r"(?:(?:bug|hot)?fix|feat|feature|release|chore|docs)/"
_NO_VALUE = (
    r"(?!https?://|[~.]{0,2}/|v?\d+\.\d|\d{4}-\d\d|id_(?:rsa|dsa|ecdsa|ed25519)"
    rf"|{_BRANCH}|(?:[\w.-]{{1,60}}/){{2}}|!(?:secret|include)\b|\d+/\w+\b|#[0-9a-f]{{3,8}}\b"
    r"|(?:ctrl|strg|alt|shift|cmd)\+|(?-i:AAAA[A-Z]3Nza)|[a-z_]{1,40}\([\w ,]{0,40}\)"
    r"|(?:sha|scram|aes|rsa|ed|base|hmac|oauth|uuid|utf|argon|blake|md|x|secp|hs|es|rs|tls|http/)"
    r"-?(?:sha-?)?\d|[a-z][\w.-]{1,30}:\d{1,3}(?:\.\d)?b\b|\w=\d"
    r"|(?-i:[A-Z]{2,5}-?\d{2,5}[A-Z]?|[A-Z]+(?:_[A-Z0-9]+)+)\b"
    r"|\S{0,60}\.(?:py|jsx?|tsx?|json|ya?ml|toml|md|txt|sh|sql|conf|env|log|csv|html|css|go|rs)\b"
    r"|(?-i:(?:[a-z0-9_-]{1,40}[.@]){1,5}[a-z]{2,10})(?::\d+)?(?:/\S*)?(?=[\s,;)]|\Z)"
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
#: A PIN or a code that a phone shows: 4711, 482913, 482 913, 47-11, 614-82-305, 1 9 8 7. Not
#: 8080:8080 or 12.5.
_NUMBER = (
    r"(?<![\w.-])(?<!\d[:/ ])(?:\d{4,8}|\d{2,4}(?:[ -]\d{2,4}){1,3}|\d\d\.\d\d|\d(?: \d){3,5})"
    r"(?![\w-]|[.:/]\d| \d)"
)
_ENDS = r"(?=\W*(?:$|\n|[,.;]))"
_VALUES = _find(_VALUE)
#: In a longer answer a year, a date, the mode of a file and `m=65536` are none.
_NUMBERS = _find(rf"(?<!=)(?!(?:(?:19|20)\d\d(?:-\d\d){{0,2}}|0[4-7][0-7]{{2}})(?![\d-])){_NUMBER}")
_TYPED_NUMBERS = _find(rf"\b(?:type|enter|tap|dial|tippe|gib)\W{{1,3}}{_NUMBER}(?! as )")
#: How a password is written: "all lower case", "with the blanks". Said of nothing else.
_SPELLED = _find(
    r"\b(?:(?:all |in )?(?:lower|upper) ?case|capital"
    r"|(?:with(?:out)?|no) (?:the |any )?(?:blanks|spaces)"
    r"|(?:klein|gro(?:ß|ss)|zusammen)geschrieben|ohne leerzeichen)\b"
)
#: name / value, name: value, "with value": how a login is written down.
_PAIRS = _find(
    rf"(?:\S\s*[/:,]\s*|\b(?:with|using|mit|und|and|then|dann)\s+|^\S+\s+)({_VALUE}){_ENDS}"
    r"|(?<![\w/:])([\w.-]{2,30}:[a-z]{6,30})(?![\w:/.])"
)
#: The same where the question speaks of a login: then the value may be a plain word.
_NAME_AND_WORD = _find(
    rf"(?!{_BRANCH}|https?:)[\w.@+-]{{2,60}}\s*(?:/|:| mit | with )\s*[^\s/]{{5,60}}"
)
_TWO_WORDS = _find(r"(?<![\w/])[\w.@-]{2,40} / [^\s/,.;]{5,40}(?=[,.;]|\s*$)")
#: Forms that need nothing else. The value may be a plain word here.
_FORMS = (
    # "the password is horsebattery", "pw: acme / horsebattery", but not "the password is not ..."
    _find(
        rf"(?:{_SECRET}|{_NAMES}|{_B}(?:pwd?|passwd|psk|pass|creds?){_E})"
        r"(?:\s*[:=]\s*|(?: \w{1,8}){0,2}? (?:is|ist|lautet) (?:(?:still|noch|immer noch) )?)"
        r"(?!(?:not|never|only|the|an?|in|on|at|of|too|still|always|now|no|ok|fine|right|correct"
        r"|stored|kept|wrong|changed|set|reset|known|gone|random|empty|old|new|enough|optional"
        r"|needed|required|expired|nicht|nur|immer|im|der|die|das|egal|weg|neu|alt|falsch)\b"
        r"|!secret|[<${%])"
        r"(?:\S{1,40}\s*/\s*)?[^\s/]{5,}"
    ),
    _find(rf"(?:{_SECRET}|{_B}pwd?{_E})[^.\n]{{0,60}}?\bset (?:it|that) to \S{{5,}}"),
    # "token abc-1!", "key is ...": these words have other meanings, so no plain word counts.
    _find(
        rf"(?:{_SECRET}|{_NAMES}|{_B}(?:pwd?|passwd|psk|pass|creds?|token|{_KEY}|login){_E})"
        r"(?:\s*[:=]\s*|\s+(?:is|ist|lautet)\s+|\s+)(?=\S{0,40}[\d!$%&*?#@])"
        rf"(?:\S{{1,40}}\s*/\s*)?{_NO_VALUE}[^\s/]{{5,}}"
    ),
    # "user acme pass horsebattery", "log in as root with changeme", "sign in with root / changeme"
    _find(
        rf"{_B}(?:users?|username|benutzer|as|als)\W{{1,3}}\S{{1,40}}?\W{{1,3}}"
        r"(?:(?:and|with|und|mit) )?(?:pass(?:word|wort)?|pwd?|kennwort)\W{1,3}(?:is |ist )?\S{4,}"
    ),
    _find(
        r"\b(?:log|sign)[ -]?(?:in|on|into)(?: (?:with|as|using))+ \S{1,40}"
        r"(?:\s*/\s*| (?:with|and|using) )(?!(?:the|an?|your|my|our|ssh|this|that)\b)\S{4,}"
    ),
    _find(
        rf"{_B}(?:pass(?:word|wort)?|kennwort)\s+{_ABOUT}(?!needed|required|please|anymore)"
        rf"[^\W\d]{{8,}}{_ENDS}"
    ),
    # "PIN 4711", "the code of the door is 4711", "4711 is the code"
    _find(
        rf"(?:{_PIN}|{_NAMES})(?:'s|,|[^.\n]{{0,30}}?\b(?:is|ist|lautet|says|with|mit))?[\s:=#]*"
        rf"{_NUMBER}"
        rf"|{_NUMBER} (?:that(?:'?s| is) |is |ist )?(?:the |your |my |der |die |dein |mein )?"
        r"(?:pin|code|otp|puk|tan|unlock)\b"
    ),
    _find(rf"{_VALUE}\W{{1,3}}(?:is|ist|as|als) (?:the |your |my |das |dein |mein )?(?:{_CLEAR})"),
    # 7KQ2-M4XT-99AB; KRQW 2ZDF NB4G S5TP; six groups of six digits; "code abcd efgh ijkl mnop"
    re.compile(
        r"\b(?=[A-Z0-9-]{0,40}\d)(?=[A-Z0-9-]{0,40}[A-Z])(?:[A-Z0-9]{4,6}-){2,}[A-Z0-9]{4,6}\b"
    ),
    re.compile(r"\b(?=[A-Z0-9 ]{0,40}\d)(?=[A-Z0-9 ]{0,40}[A-Z])(?:[A-Z0-9]{4} ){3,}[A-Z0-9]{4}\b"),
    re.compile(r"\b(?:\d{6}-){5,}\d{6}\b"),
    _find(r"\b(?:code|password|passwort|key)\W{1,3}(?:is )?(?:[a-z]{4} ){3}[a-z]{4}\b"),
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
        r"(?<!md5 )(?<!md5: )(?<![0-9a-f-])(?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{32}(?![0-9a-f-])"
    ),
    _find(r"\b(?:[0-9a-f]{2} ){15,}[0-9a-f]{2}\b"),
    # Letters of both cases, a digit and a special sign: Wx#9pl?Moon.
    re.compile(
        rf"{_START}(?=\S{{0,40}}?[a-z])(?=\S{{0,40}}?[A-Z])(?=\S{{0,40}}?\d)"
        r"(?=\S{0,40}?[!#$%&*?^~+@]\w)[^\s/()<>{}\[\]=,;:\"'`]{8,40}(?![\w/(=])"
    ),
    # Twelve words in a row without a small one between: what opens a wallet.
    re.compile(r"\b(?:[a-z]{3,8} ){11,}[a-z]{3,8}\b"),
)
#: Groups that only a word nearby makes a code: 8fk2-q9xm-r4tz, qhzv mxta wplk ryfb, 5A 11 C7 ...
_GROUPS = _find(
    rf"{_START}(?:(?=[a-z0-9-]{{0,40}}\d)(?:[a-z0-9]{{3,6}}-){{2,7}}[a-z0-9]{{3,6}}\b"
    r"|(?<!\w )(?:[a-z]{4} ){3}[a-z]{4}\b(?! [a-z]{4}\b)|(?:\d{4} ){2,}\d{4}\b"
    r"|(?:[0-9a-f]{2}[ :-]){7,}[0-9a-f]{2}\b)"
)

# --- the question -----------------------------------------------------------------------
#: "What is the password of ...", "Enter the PIN": the thing itself, not "How do we store ..." or
#: "Which rules shall apply to passwords?".
_NOT_OF = r"(?!(?:of|for|to|in|on|from|about|with|f(?:ü|ue)r|von|zu|mit|should|shall|soll\w*)\b)"
_OUTRIGHT = _find(
    r"\b(?:what(?:['’]s| is| are| was)|enter|type|paste|give me|provide|send me|tell me"
    rf"|(?:wie|was) (?:ist|lautet|lauten|sind))(?: {_NOT_OF}[\w'’@./-]{{1,30}}){{0,4}}?"
    rf" [\w-]{{0,20}}?(?:{_CLEAR}|{_PIN}|{_B}(?:login|pass(?=\W*\?|\s+(?:for|of|to)\b)){_E})s?"
    rf"{_ABOUT}"
)
#: The header alone can ask for it: "API key", "DB password".
_HEADED = _find(
    rf"(?:[\w-]{{1,12}} )?(?:{_SECRET}|{_CODES}|(?-i:PIN))\n"
    r"(?!(?:where|wo|how (?:long|many|often)|wie (?:lang|viele|oft)|which|welche\w*|should|shall|do"
    r"|does|is|are|may|can|soll\w*|darf|ist)\b)"
)
#: Then the place where it is kept is no login: "in the vault of the office".
_A_PLACE = _find(r"(?:it(?:'s| is) )?(?:in|on|at|from|under|see|ask|im|am|bei|unter|siehe)\b")
#: To a question about a password one word is enough, but not a path.
_ONE_WORD = re.compile(r"(?![~/.]|\w+://)\S{6,}")
#: "Which credentials shall I use?" / "acme horsebattery".
_FOR_A_PAIR = _find(rf"credential|{_B}creds?{_E}|(?:login|zugangs|anmelde)[ -]?dat(?:a|en)")
_A_PAIR = re.compile(r"[\w.@-]{2,40},? \S{5,40}")
#: Biscuit2019: a name has small letters, and a sign before the number.
_WORD_AND_YEAR = re.compile(r"[A-Z][a-z]{3,20}\d{1,4}\W?")
_OF_A_PASSWORD = _find(rf"(?:{_SECRET}){_ABOUT}")
_FOR_A_NUMBER = _find(
    r"\A(?!.*\b(?:port|how (?:many|much|long|often)|limit|size|year)\b)[\s\S]*?"
    rf"(?:(?:{_PIN}|{_SECRET}|{_CODES}|{_B}login{_E}){_ABOUT}|{_CLOSED}"
    rf"|{_B}(?:sms|authenticator|combination){_E})"
)
_NUMBER_ALONE = _find(rf"\W*(?:(?:it|es)(?:'s| is| says| ist)?\W+)?{_NUMBER}.{{0,40}}")
#: What an app or a web page shows to be typed elsewhere: KTQWZR, WDJB-MJHT.
_CODE_ALONE = re.compile(r"[A-Z0-9]{3,8}(?:[- ][A-Z0-9]{3,8}){0,5}")

_HAS_CLEAR, _HAS_OFTEN, _HAS_ANY, _HAS_CLOSED = map(_find, (_CLEAR, _OFTEN, _ANY, _CLOSED))
_HAS_LOCK = _find(rf"(?:{_PIN_ALONE}|{_CLEAR}){_ABOUT}|{_CLOSED}")
_SPEAKS_OF_ONE = _find(rf"{_OFTEN}|{_CLOSED}|{_B}(?:keys?|tokens|pins?){_E}")
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")


def speaks_of_a_login(text: str) -> bool:
    """Whether ``text`` holds a word for a credential, in whatever meaning."""
    return _SPEAKS_OF_ONE.search(text) is not None


def asks_for_one(question: str) -> bool:
    """Whether ``question`` asks for a login itself, and not for something about logins."""
    return _OUTRIGHT.search(question) is not None


def without_logins(question: str, around: str, typed: str) -> str:
    """``typed`` with ``[REDACTED:answer]`` for every sentence that holds a login. ``question``
    begins with its header; ``around`` holds what else Claude wrote in the dialog, by lines."""
    said = typed.strip()
    if said and _is_one(question, said):
        return HIDDEN
    spans = [m.span() for form in _FORMS for m in form.finditer(typed)]
    short = len(said) <= _SHORT
    closed = _HAS_CLEAR.search(question) or _HAS_CLOSED.search(question)
    if closed or (short and (_HAS_OFTEN.search(question) or _HAS_CLEAR.search(around))):
        spans += [m.span() for form in (_VALUES, _GROUPS) for m in form.finditer(typed)]
        if short and _SPELLED.search(typed):
            return HIDDEN
    else:
        spans += [m.span() for m in _VALUES.finditer(typed) if _before(_HAS_OFTEN, typed, m)]
    named = short and _HAS_ANY.search(question)
    if named or _HAS_ANY.search(typed):
        pairs = _PAIRS.finditer(typed)
        spans += [m.span() for m in pairs if named or _before(_HAS_ANY, typed, m)]
    if _HAS_OFTEN.search(f"{question}\n{around}"):
        spans += [m.span() for m in _TWO_WORDS.finditer(typed)]
    if _HAS_LOCK.search(f"{question}\n{around}"):
        spans += [m.span() for m in (_NUMBERS if short else _TYPED_NUMBERS).finditer(typed)]
    return _without(typed, sorted(spans)) if spans else typed


def _is_one(question: str, said: str) -> bool:
    """Whether a short answer is a login as a whole, by what the question asks for."""
    if len(said) > _SHORT:
        return False
    if (asks_for_one(question) or _HEADED.match(question)) and not _A_PLACE.match(said):
        return True
    if _ONE_WORD.fullmatch(said) and _OF_A_PASSWORD.search(question):
        return True
    if _HAS_ANY.search(question) and (
        _NAME_AND_WORD.fullmatch(said) or _WORD_AND_YEAR.fullmatch(said)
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
