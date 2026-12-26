"""kbcore.scrub_previous — the scrub rules before those of :mod:`kbcore.scrub_rules`.

A queue row is recognised by the hash of its scrubbed text, so a changed rule gives a chunk
that is already stored a new hash, and a transcript that is sent again would be read and
mined a second time. The resend guard (:mod:`kbcore.queue_guard`) therefore also looks for
the hashes that these rules give. Whoever changes a rule again adds the list that was in force
until then, and drops the oldest when no machine can send a text of that time again.
"""

from __future__ import annotations

import hashlib
import re

from kbcore.scrub import scrub
from kbcore.scrub_lines import scrub_lines
from kbcore.scrub_literals import EXCEPTIONS
from kbcore.scrub_rules import LITERALS, SECRET_PATTERNS

# In force from 23 to 26 December 2026. Several rules have the same label, in their order.
RULES = [
    (label, re.compile(pattern.pattern.replace(EXCEPTIONS, ""), pattern.flags))
    for label, pattern in SECRET_PATTERNS
    if (label, pattern) not in LITERALS
]

# In force until 23 December 2026, one rule for a label. Only what differs: an empty pattern is a
# rule that did not exist. The private-key rule is left out: the old one took seconds on text made
# to slow it down, and both remove the same from a complete key. A PGP key or a cut one, unknown
# then, counts as new.
_BEFORE = {
    "selection": "",
    "github_token": r"ghp_[A-Za-z0-9]{36}",
    "gitlab_token": "",
    "slack_token": "",
    "webhook": "",
    "telegram_token": "",
    "stripe_key": "",
    "google_api_key": "",
    "api_key": r"sk-[A-Za-z0-9\-_]{20,}",
    "ntfy_token": r"tk_[A-Za-z0-9]{8,}",
    "url_credentials": r"(?<=://)[^\s:/@]{1,64}:(?!\[REDACTED:)[^\s@/]{1,128}(?=@)",
    "basic_auth": r"(?<![\w-])(?:-{1,2}u(?:ser)?[ =]\s*|-u)"
    r"[^\s:/@]{1,64}:(?!//)(?!\[REDACTED:)\S{6,128}",
    "auth_header": r"(?i)authorization\s*:\s*(?:basic|bearer|token)\s+"
    r"(?!\[REDACTED:)[A-Za-z0-9+/=._\-]{8,}",
    "credential": r"(?i)(?:password|passwd|secret|token)\s*[=:]\s*(?!\[REDACTED:)\S{6,}",
}
OLDER = [
    (label, re.compile(_BEFORE[label]) if label in _BEFORE else pattern)
    for label, pattern in dict(RULES).items()
    if _BEFORE.get(label) != ""
]


def content_hashes(text: str) -> list[str]:
    """The hashes that a queue row with this content has if it was stored under these rules."""
    texts = scrub_lines(text, rules=RULES)[0], scrub(text, rules=OLDER)[0]
    return [hashlib.sha256(t.encode("utf-8")).hexdigest() for t in texts]
