"""kbweb.auth — signed session cookies for the web UI (Phase 6b; Inv. 11 amended).

Login checks the supplied token against ``settings.kb_token`` (constant-time)
and, on success, issues an itsdangerous-signed cookie. Every signer (session,
CSRF, OAuth state) draws its secret from :func:`_signing_secret`, which is never
``KB_TOKEN``. Anonymous access is refused everywhere except /login and /static.
Also home to the admin CSRF token (the owner-only authz carve-out's POST guard).
"""

from __future__ import annotations

import hmac
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
from itsdangerous import BadData, URLSafeTimedSerializer

from kbcore import session_board
from kbcore.config import settings

log = logging.getLogger("kbweb.auth")

# __Host- prefix (A11-3 finding 23 / deliverable 6): the browser itself then
# ENFORCES Secure + Path=/ + no Domain on the write-authorizing session cookie, so
# it can never be set over http nor scoped to a sibling host. The set_cookie/
# delete_cookie call sites in kbweb.server pass secure=True to match; the old
# unprefixed names fail to parse and force one clean re-login (no downgrade).
COOKIE = "__Host-kb_session"
_SALT = "kbweb-session"
MAX_AGE = 60 * 60 * 12  # 12 hours

# --- Google OAuth (additional sign-in path, gated by an email allowlist) ------
STATE_COOKIE = "__Host-kb_oauth_state"
_STATE_SALT = "kbweb-oauth-state"
STATE_MAX_AGE = 600  # 10 minutes — the login→callback round trip is short
# A session gives the owner the address of a channel's page (A11-5), and /status is a bookmark on
# the phone. If the owner has to sign in first, this cookie brings them back to it. No other page
# is ever remembered, so a link cannot send anybody to an address of its own choice.
NEXT_COOKIE = "__Host-kb_next"
_NEXT_RE = re.compile(r"/mail/channel/[0-9]{1,18}")
_HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)  # short: no long-poll here

_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


_PROCESS_SECRET = secrets.token_urlsafe(32)  # this start's own key, never written down


def has_own_secret() -> bool:
    """True if ``KB_WEB_SIGNING_SECRET`` is set, and to something other than ``KB_TOKEN``."""
    return settings.kb_web_signing_secret.strip() not in ("", settings.kb_token)


def _signing_secret() -> str:
    """The one secret behind EVERY web signer (session, CSRF, OAuth state).

    ``KB_WEB_SIGNING_SECRET``, or a random key of this process when it is not set, together with
    ``KB_TOKEN`` and the owner's addresses: a new master token ends every session that began
    under the old one, and so does a change of ``KB_WEB_ALLOWED_EMAILS``, because the cookie of
    an address that left the list does not say whose it is. Never ``KB_TOKEN`` alone: the session
    cookie is the word "owner" under this signature, so whoever held a copy of the master token
    could make one and open the page through the tunnel, where the token itself is refused
    (PLAN.md §10). The random key costs a new sign-in per restart.
    """
    own = settings.kb_web_signing_secret if has_own_secret() else _PROCESS_SECRET
    message = "\n".join([settings.kb_token, *sorted(settings.web_allowed_emails)])
    return hmac.new(own.encode(), message.encode(), "sha256").hexdigest()


def _serializer() -> URLSafeTimedSerializer:
    # Built per call so a rotated secret (or a test override) takes effect.
    return URLSafeTimedSerializer(_signing_secret(), salt=_SALT)


# Cookie payload = the principal IDENTITY: "owner" for the owner (master token or
# an allowlisted email), or "g:<mark>:<name>" for a grantee. Older kinds of cookie name
# nobody and force one clean re-login (no security downgrade).
OWNER_IDENTITY = "owner"


def grantee_identity(name: str, mark: str) -> str:
    """``mark``: which credential it signed in with (kbcore.principals.sign_in_mark)."""
    return f"g:{mark}:{name}"


def issue_cookie(identity: str = OWNER_IDENTITY) -> str:
    """A fresh signed session value carrying the principal identity."""
    return _serializer().dumps(identity)


def cookie_identity(value: str | None) -> str | None:
    """The signed principal identity ("owner" / "g:<mark>:<name>"), or None if the cookie
    is absent, malformed, or expired."""
    if not value:
        return None
    try:
        identity = _serializer().loads(value, max_age=MAX_AGE)
    except BadData:
        return None
    return identity if isinstance(identity, str) and identity else None


def next_page(path: str | None) -> str | None:
    """``path`` if it is a page to come back to after signing in."""
    if path == "/status" and session_board.available():
        return path
    return path if path and _NEXT_RE.fullmatch(path) else None


def cookie_valid(value: str | None) -> bool:
    """True if the cookie is present, correctly signed, and unexpired."""
    return cookie_identity(value) is not None


def token_ok(supplied: str | None) -> bool:
    """Constant-time check of a login token against KB_TOKEN."""
    return bool(supplied) and secrets.compare_digest(supplied, settings.kb_token)


def _redirect_uri() -> str:
    """The redirect_uri Google calls back on; must match login and token calls."""
    return settings.kb_web_public_url.rstrip("/") + "/auth/google/callback"


def google_login_url(state: str) -> str:
    """Build the Google authorize URL to redirect the browser to (openid email)."""
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return f"{_AUTHORIZE_URL}?{urlencode(params)}"


def exchange_google_code(code: str) -> str | None:
    """Swap an auth code for the caller's verified email, or None on any failure.

    Two hops: POST the code to Google's token endpoint, then GET userinfo with
    the returned access token. Every error path (network, HTTP status, malformed
    JSON, unverified/absent email) collapses to None — never raises to the caller.
    """
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT) as client:
            token_resp = client.post(
                _TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": _redirect_uri(),
                },
            )
            token_resp.raise_for_status()
            access_token = token_resp.json().get("access_token")
            if not access_token:
                return None
            info_resp = client.get(
                _USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}
            )
            info_resp.raise_for_status()
            info = info_resp.json()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        log.warning("google code exchange failed: %s: %s", e.__class__.__name__, e)
        return None
    email = info.get("email")
    verified = info.get("email_verified", True)  # absent ⇒ trust; present ⇒ must be truthy
    if isinstance(verified, str):
        verified = verified.strip().lower() not in ("", "false", "0")
    if not email or not verified:
        return None
    return str(email).lower()


def email_allowed(email: str) -> bool:
    """True iff email is on the (non-empty) allowlist. Empty list ⇒ deny all."""
    allowed = settings.web_allowed_emails
    return bool(allowed) and email.lower() in allowed


# --- Google Drive connect (owner's OWN Drive as the offsite backup target) -----
#
# Owner decision 2026-07-21: encrypted backups upload to the OWNER's Google Drive
# via a ONE-CLICK OAuth connect that REUSES the sign-in OAuth client and the SAME
# redirect_uri (_redirect_uri) — the callback tells drive-connect from sign-in by a
# marker carried in the (signed-cookie-validated) OAuth state, so no new
# Google-console redirect is needed. LEAST-PRIVILEGE: the Drive grant is
# 'drive.file' (app-created files only — rclone can NEVER read the rest of the
# user's Drive); 'openid email' rides along only to NAME the connected account in
# the UI. access_type=offline + prompt=consent force Google to return a
# refresh_token (needed for unattended nightly backups).
_DRIVE_SCOPE = "openid email https://www.googleapis.com/auth/drive.file"
_DRIVE_STATE_PREFIX = "drive."  # token_urlsafe never emits '.', so this cannot collide


def new_oauth_state(*, drive: bool = False) -> str:
    """A fresh random OAuth ``state`` nonce, MARKED for the drive-connect flow when
    ``drive`` is set — the marker lets google_callback branch drive-connect vs
    sign-in AFTER state_ok validates the signed state cookie (so the marker, riding
    inside the value the cookie signs, is unforgeable)."""
    nonce = secrets.token_urlsafe(24)
    return f"{_DRIVE_STATE_PREFIX}{nonce}" if drive else nonce


def state_is_drive(state: str | None) -> bool:
    """True iff a state marks a drive-connect. Read ONLY after state_ok passes: the
    signed state cookie is what makes the marker trustworthy (an attacker cannot
    mint a cookie whose signed value carries the marker)."""
    return bool(state) and state.startswith(_DRIVE_STATE_PREFIX)


def google_drive_connect_url(state: str) -> str:
    """Authorize URL to connect the owner's Google Drive as the backup target.

    Reuses the sign-in OAuth client and the SAME redirect_uri as google_login_url
    (no extra Google-console redirect). scope is least-privilege ``drive.file``
    (app-created files only); access_type=offline + prompt=consent force a
    refresh_token on first consent so rclone can refresh unattended."""
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": _DRIVE_SCOPE,
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
    }
    return f"{_AUTHORIZE_URL}?{urlencode(params)}"


def exchange_google_drive_code(code: str) -> dict | None:
    """Swap a drive-connect auth code for the offline token bundle + connected email.

    Returns ``{access_token, token_type, refresh_token, expiry, email}`` or None on
    ANY failure (never raises). The refresh_token is the crown-jewel backup secret —
    the caller stores it WRITE-ONLY in drive_token.json; it is never logged here. A
    response WITHOUT a refresh_token (re-consent not forced) is treated as failure,
    since unattended backups need one. The email (from userinfo, via the 'openid
    email' scope) names WHICH account the UI displays."""
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT) as client:
            token_resp = client.post(
                _TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": _redirect_uri(),
                },
            )
            token_resp.raise_for_status()
            payload = token_resp.json()
            access_token = payload.get("access_token")
            refresh_token = payload.get("refresh_token")
            if not access_token or not refresh_token:
                return None
            info_resp = client.get(
                _USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}
            )
            info_resp.raise_for_status()
            info = info_resp.json()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        # The message names the exception class only — never the code or a token.
        log.warning("google drive code exchange failed: %s: %s", e.__class__.__name__, e)
        return None
    email = info.get("email")
    # Parity with the sign-in path (security review 2026-07-21): an unverified
    # Google email must not name the backup account. Absent => trust (Google omits
    # it for already-verified accounts); present => must be truthy.
    if not email or not info.get("email_verified", True):
        return None
    try:
        expires_in = int(payload.get("expires_in", 0))
    except (TypeError, ValueError):
        expires_in = 0
    # rclone's token JSON wants an RFC3339 expiry (UTC — Invariant 7).
    expiry = (datetime.now(UTC) + timedelta(seconds=expires_in)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "access_token": access_token,
        "token_type": payload.get("token_type", "Bearer"),
        "refresh_token": refresh_token,
        "expiry": expiry,
        "email": str(email).lower(),
    }


# --- Admin CSRF (the ONLY state-changing web forms — Inv. 11 carve-out) -------
#
# The session cookie is SameSite=lax, which already blocks the cookie on
# cross-site POSTs; this signed token is the primary explicit gate (and covers
# legacy/lax-bypass corners), bound to the OWNER identity so a token minted for
# one identity can never authorize another. Same-origin checking is layered on
# top in views_admin (defense-in-depth).
_CSRF_SALT = "kbweb-admin-csrf"
CSRF_MAX_AGE = 60 * 60 * 2  # 2 h — re-minted on every /admin render


def _csrf_serializer() -> URLSafeTimedSerializer:
    # Distinct salt: an admin CSRF token must never validate as a session cookie
    # or OAuth state (and vice versa). Same secret source as every web signer.
    return URLSafeTimedSerializer(_signing_secret(), salt=_CSRF_SALT)


def issue_csrf(identity: str) -> str:
    """A signed anti-CSRF token bound to the signed-in identity.

    Minted into the admin page; required on every mutating admin POST."""
    return _csrf_serializer().dumps({"n": secrets.token_urlsafe(8), "id": identity})


def csrf_ok(signed: str | None, identity: str) -> bool:
    """True iff the token is present, correctly signed, unexpired, and bound to
    ``identity``. Missing/malformed/expired/foreign-identity all collapse to False."""
    if not signed:
        return False
    try:
        payload = _csrf_serializer().loads(signed, max_age=CSRF_MAX_AGE)
    except BadData:
        return False
    if not isinstance(payload, dict):
        return False
    return secrets.compare_digest(str(payload.get("id") or ""), identity)


def _state_serializer() -> URLSafeTimedSerializer:
    # Distinct salt from the session cookie so the two token classes never mix.
    return URLSafeTimedSerializer(_signing_secret(), salt=_STATE_SALT)


def issue_state(state: str) -> str:
    """Sign a short-lived OAuth ``state`` value for the state cookie (CSRF guard)."""
    return _state_serializer().dumps(state)


def state_ok(signed: str | None, expected: str) -> bool:
    """True if the signed cookie is valid, unexpired, and matches the callback state."""
    if not signed or not expected:
        return False
    try:
        original = _state_serializer().loads(signed, max_age=STATE_MAX_AGE)
    except BadData:
        return False
    return secrets.compare_digest(str(original), expected)
