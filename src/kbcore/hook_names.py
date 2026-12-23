"""kbcore.hook_names — the project and machine names that a machine's credential carries.

The session hooks name a project by one fixed rule (``kb_slugify`` in
flush-session-to-kb.sh): a folder ``my_repo`` files under ``my-repo``. A token for any other
spelling is worse than none. The hooks find it, because both spellings give the same
variable (KB_TOKEN_MY_REPO), send ``my-repo`` with it, and the KB refuses every upload. So a
credential is made for the hooks' spelling only, and both names are settled before a
one-time code is made and before one is used up. This module exists so that there is one
such rule, and because kbcore.enrolment and kbcore.project_tokens both need it.
"""

from __future__ import annotations

import hashlib
import re

from kbcore.errors import InvalidOperation

MAX_PROJECT = 63
MAX_MACHINE = 41

_MACHINE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def slugify(name: str) -> str:
    """The project that a folder called ``name`` files under: the hooks' ``kb_slugify``.
    They work on bytes, so a letter outside a-z is a separator like any other character."""
    ascii_only = name.encode("ascii", "replace").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")


def project_slug(name: str | None) -> str:
    """The hooks' spelling of ``name``, or a refusal if it has none that a token can carry."""
    slug = slugify(name or "")
    if not 1 <= len(slug) <= MAX_PROJECT:
        raise InvalidOperation(
            f"the hooks would file this under {slug[:80]!r}, and a project's name has 1 to "
            f"{MAX_PROJECT} characters of a-z, 0-9 and '-'. A .kbproject file in the folder can "
            "give it another one"
        )
    return slug


def require_slug(name: str | None) -> str:
    """``name`` if it is the hooks' spelling already; a refusal that names that one if not."""
    given, slug = (name or "").strip().lower(), project_slug(name)
    if given != slug:
        raise InvalidOperation(
            f"the hooks file {given[:80]!r} under {slug!r}, and could never use a token for "
            f"another spelling: ask again with project={slug!r}"
        )
    return slug


def fit(name: str, limit: int) -> str:
    """``name``, or its beginning and a short hash of all of it if it is too long. Cloud hosts
    often differ only at the end: cut off, two of them would have one name, and a token for
    the second would revoke the first one's."""
    if len(name) <= limit:
        return name
    digest = hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:8]
    return f"{name[: limit - 9].rstrip('._-')}-{digest}"


def machine_name(machine: str | None) -> str:
    """The machine's part of a token's name (``<project>@<machine>``), always short enough."""
    name = (machine or "").strip() or "default"
    if not _MACHINE_RE.fullmatch(name):
        raise InvalidOperation(
            "a machine's name is letters, digits, dots, dashes and underscores, and starts with a "
            "letter or digit. KB_MACHINE on that machine gives it another name"
        )
    if name.lower() == "owner":
        raise InvalidOperation("'owner' cannot be a machine name: it would read as the KB owner")
    return fit(name, MAX_MACHINE)
