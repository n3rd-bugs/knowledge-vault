"""kbweb.views_admin — OWNER-ONLY project-share admin (the Inv. 11 carve-out).

The ONLY mutating routes in the web UI (Invariant 11, amended 2026-07-18,
extended 2026-07-19 — see ADVERSARIAL_REVIEW.md Amendments A11-1/A11-2):
authorization-config actions that (a) grant / revoke a READ-ONLY project share
via ``kbcore.principals.share`` / ``ungrant`` — ``share`` can only add a right to
read, and the form's ``rw`` field is never even read — and (b) create a ``kind='google'``
email-identity grantee together with its initial read-only shares in one
submit (owner decision 2026-07-19). NEVER knowledge mutation; NEVER a secret
through the browser: the web cannot mint token principals (the kind is
hardwired "google" and never read from the form), and principal revoke /
rotate / expiry stay CLI-only. Do not broaden this module beyond share
grant/revoke/create-google-grantee.

Enforcement layers (each independently sufficient):
1. ``SessionAuthMiddleware`` returns the router's byte-identical unknown-path
   404 for ANY /admin* request whose principal is not the OWNER — before
   routing, so method probes (405s) can't reveal the surface exists.
2. Every view here re-checks ``scope.current().is_owner`` → 404 (defense in
   depth if middleware ordering ever changes).
3. Mutating POSTs additionally require an itsdangerous-signed CSRF token bound
   to the owner identity (``kbweb.auth.issue_csrf``/``csrf_ok``; 403 when
   missing/invalid/expired) and pass a same-origin Origin/Referer check.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from kbcore import principals, scope
from kbcore.errors import InvalidOperation
from kbcore.items import list_projects
from kbweb import auth, views_admin_invite
from kbweb.ui import templates

# Server-side validation for the create-grantee form. The NAME renders into
# HTML and the invite text; the EMAIL additionally rides inside a mailto: URL —
# the conservative RFC-lite shape refuses header-injection material outright
# (%0a/%0d, commas, semicolons, whitespace and control characters can't match).
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+$")
_MAX_EMAIL_LEN = 254
_MAX_NOTE_LEN = 200

# Creation-time role allowlist (A11-2a clarification): the web form may assign only
# the LOW-PRIVILEGE bundles — the exact structural parallel to the rw=False and
# kind="google" hardwiring above. Role CHANGE and contributor/reviewer assignment
# stay CLI-only (`kb principal role`); a trip-wire test pins the role-change
# service function out of every kbweb module. A forged
# role=contributor/owner/anything-else POST re-renders a 400 and creates no row.
_WEB_ROLE_ALLOWLIST = frozenset({"guest", "reader"})


def _owner_or_404() -> None:
    """A non-owner must see the byte-identical 404 an unknown path yields.

    Never 403 — the admin surface's existence is not disclosed to grantees.
    Raised as the starlette HTTPException so the DEFAULT handler renders it,
    exactly like the router's own not-found (same body, same content-type)."""
    try:
        principal = scope.current()
    except RuntimeError:  # unset principal under server mode — never assume owner
        raise HTTPException(status_code=404) from None
    if not principal.is_owner:
        raise HTTPException(status_code=404)


def _same_origin_ok(request: Request) -> bool:
    """Defense-in-depth: an Origin/Referer naming a FOREIGN host rejects the POST.

    Absent headers pass — the signed CSRF token is the primary gate; this check
    catches the cross-site case where browsers DO attach Origin (including the
    literal ``Origin: null``, whose empty netloc fails the comparison)."""
    supplied = request.headers.get("origin") or request.headers.get("referer")
    if not supplied:
        return True
    return urlsplit(supplied).netloc == request.headers.get("host", "")


async def _authorized_form(request: Request) -> FormData:
    """Owner gate + same-origin + CSRF for a mutating admin POST → the form."""
    _owner_or_404()
    if not _same_origin_ok(request):
        raise HTTPException(status_code=403, detail="cross-origin request rejected")
    form = await request.form()
    if not auth.csrf_ok(str(form.get("csrf") or ""), auth.OWNER_IDENTITY):
        raise HTTPException(status_code=403, detail="missing or invalid CSRF token")
    return form


def owner_form(work: Callable[[Request, FormData], Response]) -> Callable:
    """The endpoint for a form that only the owner may send. It is checked here, and ``work``
    runs on another thread: a slow one must not hold up everybody else's pages."""

    @functools.wraps(work)
    async def endpoint(request: Request) -> Response:
        return await run_in_threadpool(work, request, await _authorized_form(request))

    return endpoint


def _captures(infos: list[principals.PrincipalInfo]) -> set[tuple[str, str]]:
    """(token, project) for each machine that sends its sessions there. This page cannot give
    that right back, and without it they stay unsent while the token still works."""
    return {
        (p.name, project)
        for p in infos
        for project, rw in p.grants
        if rw and principals.is_machine(p) and project == p.name.split("@", 1)[0]
    }


def _admin_page(request: Request, *, error: str | None = None, status_code: int = 200) -> Response:
    """Render the dashboard (also the re-render target for form errors — no
    oracle concern: only the owner can ever see this page)."""
    infos = principals.list_principals()
    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "principals": infos,
            "readers": [p for p in infos if not (p.revoked_at or principals.is_machine(p))],
            "captures": _captures(infos),
            "projects": [p.name for p in list_projects()],
            "csrf": auth.issue_csrf(auth.OWNER_IDENTITY),
            "invites": views_admin_invite.invite_blocks(infos),
            "error": error,
        },
        status_code=status_code,
    )


def admin_view(request: Request) -> Response:  # GET /admin
    """Owner dashboard: principals + grants, the create/grant/revoke forms, and
    a copyable invite block per live google grantee."""
    _owner_or_404()
    return _admin_page(request)


@owner_form
def grant_share(request: Request, form: FormData) -> Response:  # POST /admin/grant
    name = str(form.get("name") or "").strip()
    project = str(form.get("project") or "").strip()
    # Only grant a project that actually exists (same wall as create_grantee) —
    # an unknown string would otherwise upsert a dormant phantom grant that goes
    # live if a project of that name is ever created. ``share`` has no rw at all
    # (owner decision): the web admin only ever creates read-only shares.
    if project not in {p.name for p in list_projects()}:
        return _admin_page(request, error=f"unknown project {project!r}", status_code=400)
    try:
        principals.share(name, project)
    except InvalidOperation as e:  # a machine's token, which the form does not offer
        return _admin_page(request, error=str(e), status_code=400)
    return RedirectResponse("/admin", status_code=303)


@owner_form
def revoke_share(request: Request, form: FormData) -> Response:  # POST /admin/revoke
    name = str(form.get("name") or "").strip()
    project = str(form.get("project") or "").strip()
    if (name, project) in _captures(principals.list_principals()):
        error = (
            f"{name} sends its sessions to {project} with this right, and it cannot be given back "
            f"here. To shut the machine out: kb principal revoke {name}"
        )
        return _admin_page(request, error=error, status_code=400)
    principals.ungrant(name, project)
    return RedirectResponse("/admin", status_code=303)


def _grantee_form_error(name: str, email: str, note: str, role: str) -> str | None:
    """First validation failure of the create-grantee form, or None."""
    if not _NAME_RE.fullmatch(name):
        return "name must be a slug matching [a-z0-9][a-z0-9._-]{0,62}"
    if len(email) > _MAX_EMAIL_LEN or not _EMAIL_RE.fullmatch(email):
        return "email must be a plain address (no spaces, %, commas or semicolons)"
    if len(note) > _MAX_NOTE_LEN:
        return f"note must be {_MAX_NOTE_LEN} characters or fewer"
    if role not in _WEB_ROLE_ALLOWLIST:
        # Only the owner can ever see this page, so naming the two permitted
        # values leaks nothing (the grantee-facing wall is the byte-identical 404).
        return "role must be guest or reader (other roles are CLI-only)"
    return None


@owner_form
def create_grantee(request: Request, form: FormData) -> Response:  # POST /admin/principal
    """Create a google grantee + its initial READ-ONLY shares in one submit.

    The kind is HARDWIRED "google" (owner decision 2026-07-19): the web never
    mints a token principal — no secret may ever transit a browser — and a
    forged ``kind`` form field is never even read. Every grant is a right to read.
    The role field is restricted to _WEB_ROLE_ALLOWLIST (A11-2a): a forged
    elevated role is a 400 re-render, no row created."""
    name = str(form.get("name") or "").strip()
    email = str(form.get("email") or "").strip().lower()
    note = str(form.get("note") or "").strip()
    # Absent/empty field defaults to 'reader' — parity with a pre-role form POST
    # (zero behavior change for existing clients of this owner-only endpoint).
    role = str(form.get("role") or "reader").strip()
    error = _grantee_form_error(name, email, note, role)
    if error is not None:
        return _admin_page(request, error=error, status_code=400)
    try:
        principals.create_principal(name, kind="google", email=email, note=note or None, role=role)
    except InvalidOperation as e:  # e.g. duplicate name — re-render with the message
        return _admin_page(request, error=str(e), status_code=400)
    # Grant ONLY projects that actually exist (checked against list_projects,
    # owner context) — arbitrary submitted strings are silently skipped.
    known = {p.name for p in list_projects()}
    for value in form.getlist("projects"):
        project = str(value).strip()
        if project in known:
            principals.share(name, project)
    return RedirectResponse("/admin", status_code=303)


ROUTES = [
    Route("/admin", admin_view),
    Route("/admin/grant", grant_share, methods=["POST"]),
    Route("/admin/revoke", revoke_share, methods=["POST"]),
    Route("/admin/principal", create_grantee, methods=["POST"]),
]
