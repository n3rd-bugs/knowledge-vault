"""kbweb.browser_rules — the headers on every answer that tell the browser what it may do.

The page shows text that sessions wrote, and since 2026-12-21 it shares one public address with
the connector's sign-in (docs/PUBLIC_ADDRESS.md). The templates escape that text; should markup
ever slip through, the browser still runs nothing but the page's own script files.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from starlette.responses import Response

from kbcore.config import settings

# HSTS (A11-3 finding 23 / deliverable 6): Secure cookies stop cleartext REPLAY,
# but only HSTS stops the browser's initial plaintext emission (and MITM phishing
# of the login token) after the first visit — set on EVERY response, walls and
# data pages alike, so it is never a distinguishing header (the ghost harness
# compares body/status/content-type, not this).
_HSTS = "max-age=31536000"


def policy() -> str:
    """The Content-Security-Policy. Inline STYLES are allowed (the templates use them), inline
    scripts are not. The setup page's "run now" button talks to the REST address."""
    rest = urlsplit(settings.kb_public_rest_url or "")
    connect = f"'self' {rest.scheme}://{rest.netloc}" if rest.scheme and rest.netloc else "'self'"
    return "; ".join(
        (
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data:",
            f"connect-src {connect}",
            "form-action 'self'",
            "base-uri 'none'",
            "frame-ancestors 'none'",
        )
    )


def add(response: Response, path: str) -> None:
    response.headers.setdefault("Strict-Transport-Security", _HSTS)
    response.headers.setdefault("Content-Security-Policy", policy())
    # Without this a script tag could still run an export or another answer as a script.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    # A cache in front of the page goes by the ending of the address and not by the cookie:
    # Cloudflare keeps /export.csv?q=... and /tags/x.css for two hours when an answer does not
    # forbid it, and gives it to whoever asks next, signed in or not (panel of 2026-12-26).
    if not path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "private, no-store")
