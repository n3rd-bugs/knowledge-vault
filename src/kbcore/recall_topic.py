"""kbcore.recall_topic — does a prompt name anything that a note could be about? (PLAN.md §7.2)

"Whats the current status" and "yes, push it now" steer the work and name no subject. The search
finds the nearest notes to them all the same, and every session pays for reading those. So a
prompt that is made of such words alone is not searched for. One other word is enough, because
a question that is not asked costs more than three notes too many: "status of row 512".
"""

from __future__ import annotations

import re

#: The words that the hook does not count (kb-session-brief.sh), as they stand there.
STOP = frozenset(
    """a an and or but is are was were be been do does did to of in on for with at by from as it
    its the this that these those i we you they them my our your me us so if then else when what
    which who how why where can could should would will shall may might must not no yes yep ok
    okay please thanks thank just now also too very more less some any all both each most other
    same only again once here there about into over out up down off review update check look see
    make let lets get got need want try use go run continue proceed done sure fine right good
    nice great""".split()
)
#: What a person says to steer a session. Not here on purpose: server, port and other things.
STEER = frozenset(
    """status state current currents currently whats next progress pending remaining rest left far
    thing things everything anything resume resumed resuming pause paused pausing start started
    starting stop wait hold keep keeping ahead finish finished complete completed ready step steps
    phase phases point part first last checkpoint stable session sessions soon later today tonight
    tomorrow morning evening before after while until since still yet already possible needed
    necessary push commit merge deploy release publish reboot rebooted rebooting restart restarted
    proposed recommended suggested agreed approved option posted save conserve token tokens codex
    claude am im were have has had been""".split()
)
#: What is to be done with something. Alone it names nothing: "fix it please".
DO = frozenset(
    """fix fixed explain explained add added remove removed change changed rename simplify refactor
    improve test tested""".split()
)
#: The words of STEER that are the thing itself beside one of DO: "fix the deploy". What can be a
#: command as well needs its article: "fix it and deploy" only steers.
_THING = re.compile(
    r"\b(?:(?:the|an?|this|that|our|my|your)\s+(?:push|commit|merge|deploy|release|reboot|restart)"
    r"|tokens?|codex|claude|sessions?|status|state|checkpoint|option)\b"
)
#: Whoever asks how or why wants to know something, also with no other word: "how do we deploy".
ASKING = frozenset({"how", "why"})

_WORD = re.compile(r"[^\W_]+")  # letters and digits of any script
_APOSTROPHES = str.maketrans("", "", "'’")


def has_topic(text: str) -> bool:
    """Whether one word of ``text`` can name a thing."""
    text = text.lower().translate(_APOSTROPHES)
    words = _WORD.findall(text)
    if any(map(_names, words)):
        return True
    return not DO.isdisjoint(words) and _THING.search(text) is not None


def _names(word: str) -> bool:
    if word in ASKING:
        return True
    if len(word) < 2 or word in STOP or word in STEER or word in DO:
        return False
    return len(word) > 2 or not word.isdigit()  # "phase 5", but "row 512"
