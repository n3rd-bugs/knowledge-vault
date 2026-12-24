"""kbcore.login_question — whether a question of a dialog asks for a login, or for something else.

"What is the password of the test box?" asks for it, "Which hash for the passwords?" does not, and
both hold the same word. For :mod:`kbcore.typed_login`.
"""

from __future__ import annotations

import re

from kbcore.login_words import ABOUT, ANY, CLEAR, CODES, PIN, SECRET, B, E, find

#: "What is the password of ...", "Enter the PIN": the thing itself, not "How do we store ..." or
#: "Which rules shall apply to passwords?".
_NOT_OF = r"(?!(?:of|for|to|in|on|from|about|with|f(?:ü|ue)r|von|zu|mit|should|shall|soll\w*)\b)"
#: "What is the token lifetime?", "... the password minimum for admins?" ask for no login: another
#: noun ends what is asked for. These words may stand there and are none.
_ITS = (
    r"(?:\s+(?!(?:again|now|then|there|here|please|today|below|above|exactly|currently|itself|value"
    r"|string|details|data|name|you|that|dort|hier|jetzt|denn|noch\w*|mal|bitte|genau|gleich"
    r"|daf(?:ü|ue)r|dazu)\b)[\w-]{3,30}(?:\s*\?|\s+(?:of|for|per|in|on|to|at|f(?:ü|ue)r|von)\b))"
)
_OUTRIGHT = find(
    r"\b(?:what(?:['’]s| is| are| was)|enter|type|paste|give me|provide|send me|tell me"
    rf"|(?:wie|was) (?:ist|lautet|lauten|sind))(?: {_NOT_OF}[\w'’@./-]{{1,30}}){{0,4}}?"
    rf" [\w-]{{0,20}}?(?:{CLEAR}|{PIN}|{B}(?:login|pass(?=\W*\?|\s+(?:for|of|to)\b)){E})s?"
    rf"{ABOUT}(?!{_ITS})"
    # "The archive asks for a password. What is it?", "What should the password for acme be?"
    rf"|(?:{CLEAR}|{PIN}){ABOUT}[^?\n]{{0,60}}[.:;,!] (?:so |and |und )?"
    r"(?:what (?:is|was) (?:it|that)|what (?:should|shall|do|must) i (?:enter|type)"
    r"|wie (?:lautet|ist) (?:es|er|sie|das|die|der)|was (?:soll|muss) ich ein\w+)\b"
    rf"|\bwhat (?:should|shall|must|will) (?:{_NOT_OF}[\w@./-]{{1,30}} ){{0,4}}?[\w-]{{0,20}}?"
    rf"(?:{CLEAR}|{PIN})(?: (?:of|for|to|on|in) [^?\n]{{1,60}})? be\b"
)
#: Backticks, quotes and stars in a question say nothing: "What is the `DB_PASS`?".
_MARKS = re.compile(r"[`*\"“”„]+|(?<=[^\S\n])[^\S\n]+")
#: Words for what gets somebody in, or for a value: "which user", "which number".
_ONE = (
    rf"(?:{ANY}|{CODES}|{B}(?:{PIN}|secret|logins?|names?|words?|phrases?|numbers?|values?|strings?"
    r"|combinations?|letters|digits|characters|zeichen|w(?:o|ö|oe)rt\w*|nummer|zahl|ones?|data|daten)"
    rf"{E}){ABOUT}"
)
_GET_IN = (
    r"\b(?:(?:log|sign)(?:ged|ed)? (?:in|on)|connect|reach|access|open|unlock|authenticate|join"
    r"|get (?:in|into|past|at)|\w*melden|einloggen|entsperr\w*|(?:ö|oe)ffn\w*)\b"
)
_VERB = (
    r"(?:should|shall|do|does|did|can|could|may|must|will|would|is|are|was|were|has|have|gets?|needs?"
    r"|soll\w*|darf|d(?:ü|ue)rfen|kann|k(?:ö|oe)nn\w*|muss|m(?:ü|ue)ssen|ist|sind|hat|haben|braucht)"
)
_FOR = r"(?:for|of|in|on|to|at|from|with|f(?:ü|ue)r|von|bei|mit|nehmen|w(?:ä|ae)hlen)"
_NO_NOUN = rf"(?!(?:{_VERB}|{_FOR}|i|we|you|ich|wir)\b)"
_OTHER_NOUN = rf"{_NO_NOUN}(?![\w-]{{0,30}}?{_ONE})[\w/-]{{1,30}} "
#: A question for something else, whatever words it holds: "How long does a login last?", "Who
#: checks the password?", "Which hash for the passwords?", "How should the token be stored?". What
#: is typed there is no login, unless it says so itself. No such question is one with a second
#: question in it, and none where somebody shall get in: "Which customer shall I sign in as?".
_ELSE = find(
    r"\A\W*+(?:(?:and|so|but|und|also|aber) )?"
    r"(?![^?]{0,300}?(?:,| and| or| und| oder) (?:\w+ )?"
    r"(?:which|what|who|how|can|could|do|welche\w*|was|wer|wie|kann\w*)\b)"
    rf"(?![^?]{{0,200}}?\b(?:i|me|we|us|ich|mich|wir|uns)\b[^?]{{0,60}}?{_GET_IN})"
    r"(?:(?:who|wer) (?!knows?|ha[sv]e?\b|kennt|hat|wei(?:ß|ss))"
    r"|(?:wem|wen|wann|warum|wieso|wozu)\b"
    rf"|(?:when|why) {_VERB}\b"
    rf"|(?:what|wie|was) (?:is|are|ist|sind) (?:[\w-]{{1,30}} ){{0,3}}?(?:{CLEAR}|{PIN}){_ITS}"
    r"|(?:how|wie) ?(?:long|lange?|many|much|viele?|often|oft|big|gro(?:ß|ss)|large|old|alt)\b"
    r"|(?:what|was) (?:(?:should|will|would|soll|wird) )?(?:happens?|passier\w+|geschieht)\b"
    rf"|(?:\w{{2,6}} )?(?:which|what|welche[rsnm]?) (?!of\b|{_VERB}\b)"
    r"(?!\w+ (?:the|an?|my|me|us|it)\b)"
    rf"(?![^?]{{0,100}}?\b{_VERB} (?!{_GET_IN})[^?]{{1,60}}?{_GET_IN})"
    # "which key size should": the last word counts; "which code came on" ends in none
    rf"(?:{_NO_NOUN}[\w/-]{{1,30}} ){{0,2}}?{_OTHER_NOUN}{_VERB}\b"
    rf"|(?:which|welche[rsnm]?) (?:{_OTHER_NOUN}){{1,3}}?{_FOR}\b"
    r"|(?:where|wo) (?:should|shall|do|does|will|soll\w*|werden|wird)\b(?! (?:i|ich)\b)"
    r"|(?:how|what) (?:should|shall|do) (?:i|we) (?:name|call|label)\b"
    r"|(?:how|what|wie|was) (?:should|shall|soll\w*) (?!(?:i|we|you|it|ich|wir|es)\b)"
    rf"(?![^?]{{0,200}}?(?:{_GET_IN}|\b(?:use|type|enter|send|eingeben|nutzen)\b))"
    r"(?:[^?]{0,60}? (?:be [\w-]+ed|werden)\b"
    rf"|(?!(?:[\w/-]{{1,30}} ){{0,3}}?[\w-]{{0,30}}?{_ONE})))"
)
#: The header alone can ask for it: "API key", "DB password". Not where the question is how to go
#: on: "The script needs an API key. How should I pass it?"
_HEADED = find(
    rf"(?:[\w-]{{1,12}} )?(?:{SECRET}|{CODES}|(?-i:PIN))\n"
    r"(?!(?:should|shall|do|does|is|are|may|can|soll\w*|darf|ist)\b"
    r"|(?:[^\n]{0,500}?[.!?:] )?(?:where|wo|how|wie (?!lautet|ist|hei(?:ß|ss)t)|which|welche\w*)\b)"
)


def asks_for_one(question: str) -> bool:
    """Whether ``question`` asks for a login itself, and not for something about logins."""
    return _OUTRIGHT.search(_MARKS.sub("", question)) is not None


def topic(question: str) -> str:
    """``question``, but without its header and its last sentence if that asks for something else:
    then their words say nothing about the answer."""
    body = question.partition("\n")[2].rstrip()
    last = max(body.rfind(end, 0, -1) for end in (". ", "? ", "! ", ": ", "\n")) + 1
    return body[:last] if _ELSE.match(body[last:]) else question


def plain(question: str) -> str:
    """``question`` without the signs of Markdown and without double blanks."""
    return _MARKS.sub("", question)


def header_asks(question: str) -> bool:
    """Whether the header alone asks for a login, and the question behind it for nothing else."""
    return _HEADED.match(question) is not None
