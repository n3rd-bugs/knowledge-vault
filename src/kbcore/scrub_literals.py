"""Quoted passwords, firmware settings and tokens with a fixed prefix."""

from __future__ import annotations

import re

_PASSWORD = r"(?i:passw(?:or)?d|passphrase)"
_PLACEHOLDER = rf"""(?: (?i:your-password|changeme) | <[^>\r\n"]{{0,80}}>
    | (?i:enter|type) \x20 (?i:your|a|the) \x20 {_PASSWORD} ) (?=\\{{0,7}}["'])"""
# A call with a named argument can stand where a setting would have a value.
EXCEPTIONS = rf"""  | [A-Za-z_][\w.]{{0,60}}+ \( \w{{1,40}} = \\{{0,7}}["']
  | {_PLACEHOLDER}
"""

_NAME = r"(?i:(?:[a-z0-9_]{1,60}_)?(?:password|passwd|pass|stapsk|psk|secret|token|api_key|auth))"
_VALUE = rf"""(?! \[(?:REDACTED|HIDDEN): | \$\{{ | {_PLACEHOLDER}
               | [*.xX\#_-]{{6,80}} \\{{0,7}}["'] )"""


def _quoted(spaces: bool) -> str:
    # Each layer of JSON doubles the backslashes and adds one before a double quote.
    forms = []
    for n in (0, 1, 3, 7):
        quote = rf'\\{{{n}}}"' if n else '"'
        char = rf'(?: [^"\\\r\n] | \\{{{2 * n + 1}}}" | \\{{{n + 1}}} [^"rn\r\n] )'
        forms.append(_literal(quote, char, spaces))
    if spaces:
        forms.append(_literal("'", r"""(?: [^'"\\\r\n] | "(?!\s*[,}\]]) | \\[^nr\r\n] )""", True))
    return " | ".join(forms)


def _literal(quote: str, char: str, spaces: bool) -> str:
    if not spaces:
        return rf"({quote}) {_VALUE} {char}{{6,}}+ (?={quote})"
    # Not `grep 'password=' FILE; sed 'x'`: there this quote ends one text before the next begins.
    return rf"({quote}) (?!\x20) {_VALUE} (?= {char}{{0,127}}? \x20 ) {char}{{6,128}}+ (?={quote})"


def rules(slash: str, blank: str, arg: str) -> list[tuple[str, re.Pattern[str]]]:
    gap = rf"{blank}*+"
    firmware = rf"""( \#define {blank}++ {_NAME} {blank}++
                    | (?: char {gap} \* {gap} | (?:char|String) {blank}++ )
                      {_NAME} (?: {gap} \[ {gap} \d{{0,5}} {gap} \] )? {gap} = {gap} )
                    (?: {_quoted(False)} )"""
    spaced = rf"""( {_PASSWORD} (?: (?: \\{{0,7}}["'] )? {gap} [=:] {gap} | {blank}++ )
                  | sshpass {arg}{{0,3}} {blank}++ -p {gap} )
                  (?: {_quoted(True)} )"""
    return [
        (
            "webhook",
            re.compile(
                rf"(webhook\.office\.com{slash}webhookb2{slash})"
                rf"(?:[A-Za-z0-9_@=-]|{slash}|%40){{20,}}",
                re.I,
            ),
        ),
        ("aws_key", re.compile(r"ASIA[0-9A-Z]{16}")),
        ("huggingface_token", re.compile(r"hf_[A-Za-z0-9]{30,}")),
        ("npm_token", re.compile(r"npm_[A-Za-z0-9]{36,}")),
        ("pypi_token", re.compile(r"pypi-[A-Za-z0-9_-]{40,}")),
        ("tailscale_token", re.compile(r"tskey-[A-Za-z0-9_-]{20,}")),
        ("stripe_key", re.compile(r"(?:sk_test_|whsec_)[A-Za-z0-9]{16,}")),
        ("slack_token", re.compile(r"xapp-[A-Za-z0-9-]{20,}")),
        ("digitalocean_token", re.compile(r"dop_v1_[a-fA-F0-9]{64}")),
        ("sendgrid_token", re.compile(r"SG\.[\w-]{22}\.[\w-]{43}")),
        ("credential", re.compile(firmware, re.X)),
        ("credential", re.compile(spaced, re.X)),
    ]
