"""kbcore.login_words — the words that speak of a login, sorted by how much each says.

Pieces of patterns for :mod:`kbcore.typed_login` and :mod:`kbcore.login_question`, which say what
they count for.
"""

from __future__ import annotations

import re


def find(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


# "_" ends a word here: DB_PASS and WEATHER_TOKEN hold one each.
B, E = r"(?<![^\W_])", r"(?![^\W_])"
#: Also as a part of a longer word: "WLAN-Passwort", "credentials".
SECRET = (
    r"(?:pass|seed.?|recovery.?)(?:word|phrase|code)|secret(?!ar)|(?:api|auth).?key"
    r"|access.?token|credential|(?:pass|kenn)w(?:o|ö|oe)rt|geheimzahl"
    r"|(?:zugangs|anmelde|login)-?daten"
)
CODES = (
    r"(?:one-?time|verification|security|access|recovery|backup|pairing|unlock|sms|app|device"
    r"|einmal|best(?:ä|ae)tigungs|zugangs|sicherheits|\d[ -]?digit)[ -]?codes?"
)
#: DB_PASS, botToken.
NAMES = rf"_pass{E}|(?-i:(?<=[a-z])(?:Token|Key|Pass|Pwd|Pin)(?![a-z]))"
CLEAR = rf"{SECRET}|{NAMES}|{B}(?:pwd?|passwd|psk|puk|otp|2fa|passkeys?|creds?|token|{CODES}){E}"
#: Not the primary key of a table and not the one on a keyboard.
KEY = (
    r"(?<!primary )(?<!foreign )(?<!unique )(?<!cache )(?<!sort )(?<!partition )(?<!slash )"
    r"(?<!escape )(?<!arrow )keys?(?! (?:on|column|fob|of the (?:table|row|map|index|cache))s?\b)"
)
OFTEN = (
    rf"{CLEAR}|schl(?:ü|ue)ssel|zugang|{B}(?:store|key|rcon|become|sudo|root)[ _-]?pass{E}"
    r"|\b(?:opens?|unlocks?) with\b"
    rf"|{B}(?:{KEY}|(?:log|sign)[ -]?(?:ins?|into|on)|unlock|bearer|anmeld\w+){E}"
)
ANY = (
    rf"{OFTEN}|{B}(?:users?|usernames?|accounts?|auth(?:enticat\w+)?|access|ssh|connect|reach"
    rf"|get into|wi-?fi|wlan|guests?|benutzer\w*|konto|\w{{1,20}}konto|melde|root|admin){E}"
)
#: That something is closed says as clearly as a word for it that a login is asked for.
CLOSED = (
    rf"{B}(?:encrypted|locked|unlock\w*|disarm|second factor|two-?factor|child lock"
    r"|sign(?:s|ed)? in|log(?:s|ged)? in"
    r"|(?:refuse|ask|want)[sd]?(?: for)? (?:the|a|my) (?:login|sign-?in|sign-?on)"
    r"|entsperr\w*|gesperrt\w*|verschl(?:ü|ue)ssel\w*|anmeld\w+|entsch(?:ä|ae)rf\w*|paired)"
    rf"{E}"
)
#: "Which error code?" / "4001" is no PIN, nor is it one that a file shall pin.
_NO_PIN = "".join(
    f"(?<!{word} )"
    for word in "error exit status return result response http country area zip postal".split()
)
PIN_ALONE = (
    r"(?:\b(?:pincode|puk|otp|2fa|tan|unlock)|(?-i:\bPIN(?:-?[Cc]ode)?)|\bpin(?=\W{0,3}\d{4})"
    rf"|(?:\A|\b(?:the|its|your|my|an?|new|old|die|der|den|deine?|meine?) |[,;:.] ?)pin){E}"
    r"(?!\s*\d{1,2}\b)"
)
PIN = rf"(?:{PIN_ALONE}|{B}{_NO_PIN}code{E})"
#: Behind such a word these say that it is about logins and is none: "password policy".
ABOUT = (
    r"(?![ -]?(?:\w{1,40} )?(?:managers?|polic\w+|rules?|hash\w*|scan\w*|pages?|fields?|forms?"
    r"|files?|prompts?|resets?|changes?|checks?|length|limits?|budget|stores?|vaults?|button|methods?"
    r"|formats?|types?|drives?|bugs?|errors?|shall drive)\b)"
)
