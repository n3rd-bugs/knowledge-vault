"""kbcore.scrub — secret redaction on every ingest (SEC-2, PLAN.md §5.3).

Matches are replaced with ``[REDACTED:{label}]`` and counted per label so the
item carries ``meta.redactions`` and can be flagged in review. The rules are in
:mod:`kbcore.scrub_rules`; a queue row goes through :mod:`kbcore.scrub_lines`.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache

from kbcore.scrub_rules import SECRET_PATTERNS

Rules = list[tuple[str, re.Pattern[str]]]

# What :mod:`kbcore.read_mask` writes instead when it shows a text that still holds a secret.
# A masked text can come back (a correction, a transcript of the session that read it), and
# then it holds no secret any more: it is stored with the ordinary marker. The word "label"
# is left alone, because that is how the documents write the marker.
HIDDEN = "HIDDEN"
_WAS_HIDDEN = re.compile(r"\[HIDDEN:(?!label\])([a-z_]+\])")


# Every kbcore function that MINTS or returns a PLAINTEXT secret, mapped to the
# SECRET_PATTERNS label that must redact its output by SHAPE (a secret minted for
# ANOTHER machine has no config-value entry on this box, so only its shape can
# save it). CLAUDE.md rule 12: every secret this system issues needs a scrub
# pattern so it cannot survive ingest. The tripwire in
# tests/test_scrub_credentials.py asserts each label here is a real
# SECRET_PATTERNS entry AND each function still exists — so the NEXT minter added
# without a matching pattern fails the build instead of shipping an unredactable
# credential (kbg_, kbe_ and tk_ were each missed in turn before this was a check).
#
# MARKER CONVENTION (review #3 wave D, 2026-08-14) — the OTHER direction, tied
# to source rather than to this dict's author remembering it exists: every
# minter's docstring carries the sentence "returns the plaintext secret exactly
# once", and tests/test_capture_funnel.py greps kbcore for that marker and fails
# if any marked function is absent from this registry. A NEW minter therefore
# writes the marker (the review convention for any function handing back a
# plaintext credential) and the tripwire catches the registry omission
# mechanically. store_drive_token is the one registry entry WITHOUT the marker:
# it RECEIVES the secret as an argument and returns nothing, so the sentence
# would be false in its docstring — it stays hand-registered here.
MINTED_SECRETS: dict[str, str] = {
    "kbcore.principals.create_principal": "kb_token",  # kbg_ grantee bearer
    "kbcore.principals.rotate": "kb_token",
    "kbcore.principals.restore": "kb_token",
    "kbcore.project_tokens.issue": "kb_token",  # kbg_ per-project token
    "kbcore.enrolment.mint_code": "kb_enrol_code",  # kbe_ enrolment code
    "kbcore.offsite_config.generate_age_keypair": "age_identity",  # AGE-SECRET-KEY-1…
    "kbcore.offsite_config.store_drive_token": "google_refresh_token",  # 1//0…
}


# --- this deployment's OWN secrets, by exact value ----------------------------
#
# The shape patterns above catch a credential wherever it appears, including ones
# this box never held. They cannot catch a secret with no distinctive shape — a
# database password, a Google client secret, a web signing secret — unless it
# happens to be written as `password=…`. Those ARE known to this process: they
# are Settings fields. So the second layer walks the config and redacts the
# literal values, generalizing what used to be a hand-written special case for
# ``kb_token`` alone. Adding a credential to config now makes it redactable
# without touching this file (tests/test_scrub_credentials.py is the tripwire
# that says so out loud).
_CREDENTIAL_FIELD_RE = re.compile(r"(?i)token|password|secret")

# Values that are placeholders, not secrets — redacting them would mangle prose
# and, worse, teach reviewers to ignore [REDACTED] markers.
_PLACEHOLDER_VALUES = frozenset(
    {"change-me", "change-me-long-random", "changeme", "none", "null", "unset"}
)
# Short strings are far more likely to be an English word than a credential.
_MIN_OWN_SECRET_LEN = 12


@lru_cache(maxsize=1)
def credential_setting_fields() -> tuple[str, ...]:
    """Names of every ``Settings`` field that holds a credential (str-typed and
    named ``*token*``/``*password*``/``*secret*``).

    Derived from the model, never hand-listed: a new credential setting is picked
    up automatically. Field NAMES are cached (they are fixed at import); the
    VALUES are read per call, so a test that monkeypatches settings still works.
    """
    from kbcore.config import Settings

    return tuple(
        sorted(
            name
            for name, field in Settings.model_fields.items()
            if _CREDENTIAL_FIELD_RE.search(name) and field.annotation is str
        )
    )


def own_secrets() -> list[tuple[str, str]]:
    """``[(label, value)]`` for the credentials THIS deployment holds, longest
    value first so a secret that contains another is redacted whole."""
    from kbcore.config import settings  # local import — scrub stays dependency-light

    found: list[tuple[str, str]] = []
    for name in credential_setting_fields():
        value = getattr(settings, name, None)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if len(value) < _MIN_OWN_SECRET_LEN or value.lower() in _PLACEHOLDER_VALUES:
            continue
        found.append((name, value))
    found.sort(key=lambda pair: len(pair[1]), reverse=True)
    return found


def merge_redactions(dst: dict[str, int], src: dict[str, int]) -> None:
    """Fold scrub counts from ``src`` into ``dst`` (accumulate per label).

    Lets the ingest chokepoint accumulate redaction counts across every scrubbed
    field (title, body, uri, tags, code_ref, meta) into one ``meta.redactions``.
    """
    for label, count in src.items():
        dst[label] = dst.get(label, 0) + count


def scrub_value(
    value: str,
    redactions: dict[str, int],
    key: str = "",
    marker: str = "REDACTED",
    rules: Rules = SECRET_PATTERNS,
) -> str:
    """:func:`scrub` for a value that stands behind ``key`` in an object: ``"password": "…"``
    says what it is only with both. What was found is counted into ``redactions``."""
    head = f'"{key}": "' if key else ""
    if (
        rules is SECRET_PATTERNS
        and " " in value
        and key.lower().endswith(("password", "passwd", "passphrase"))
    ):
        # In a decoded field a quote inside the password must not end it.
        clean, found = scrub(head[:-1] + json.dumps(value, ensure_ascii=False), marker, rules)
        if clean == head + f'[{marker}:credential]"':
            merge_redactions(redactions, found)
            return f"[{marker}:credential]"
    clean, found = scrub(head + value, marker, rules)
    if not clean.startswith(head):  # the key held something itself
        head = ""
        clean, found = scrub(value, marker, rules)
    merge_redactions(redactions, found)
    return clean[len(head) :]


def scrub_tree(value: object, redactions: dict[str, int], key: str = "") -> object:
    """Scrub every STRING leaf of a JSON-ish value (str / list / dict), folding
    redaction counts into ``redactions``; non-string leaves pass through.

    A11-3 finding 24 (the kbcore chokepoint, Invariant 2): the ingest path used to
    scrub only title/body, so a secret pasted into a uri, a tag, or a code_ref/meta
    string stored unredacted and rendered live in the owner's item/review views.
    Recursing here lets ingest_in redact all of them at the single write point.
    Deterministic ⇒ idempotent (a re-scrub of already-redacted text is a no-op).
    """
    if isinstance(value, str):
        return scrub_value(value, redactions, key)
    if isinstance(value, dict):
        return {k: scrub_tree(v, redactions, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_tree(v, redactions) for v in value]
    return value


def scrub(
    text: str,
    marker: str = "REDACTED",
    rules: Rules = SECRET_PATTERNS,
) -> tuple[str, dict[str, int]]:
    """Redact secrets from *text*.

    Returns ``(clean_text, redactions)`` where redactions maps label -> count.
    Runs on every ingest path before anything is stored (SEC-2). ``marker`` is the
    word in front of the label (:mod:`kbcore.read_mask` passes another one), ``rules``
    the list to apply (:mod:`kbcore.scrub_previous` passes the one before this).
    """
    redactions: dict[str, int] = {}
    # Postgres TEXT cannot store NUL (\x00); a transcript message carrying a
    # literal  (json.loads decodes it to a real NUL) would otherwise crash
    # the enqueue INSERT and — on the LOCAL path — wedge behind an advanced
    # checkpoint. Strip NUL before anything else. (Counted so it's visible.)
    if "\x00" in text:
        redactions["nul_stripped"] = text.count("\x00")
        text = text.replace("\x00", "")
    if marker != HIDDEN and "[HIDDEN:" in text:
        text = _WAS_HIDDEN.sub(r"[REDACTED:\1", text)
    # This deployment's OWN secrets, wherever they appear (bare, in a config
    # snippet, in a flushed transcript of a kb_setup conversation) — the generic
    # token= pattern only catches prefixed forms, and a db password has no shape
    # at all. Exact match, no regex risk. Runs BEFORE the shape patterns so the
    # redaction is labelled with the setting it came from.
    for label, value in own_secrets():
        if value in text:
            n = text.count(value)
            text = text.replace(value, f"[{marker}:{label}]")
            redactions[label] = redactions.get(label, 0) + n
    for label, pattern in rules:
        if label == "jwt" and "eyJ" not in text:
            continue  # its search is the slowest of all, and this test costs nothing
        if not pattern.search(text):
            continue  # most texts hold nothing, and `subn` is slow to say so in a short one
        kept = "".join(f"\\{i + 1}" for i in range(pattern.groups))  # see scrub_rules
        text, n = pattern.subn(f"{kept}[{marker}:{label}]", text)
        redactions[label] = redactions.get(label, 0) + n
    return text, redactions
