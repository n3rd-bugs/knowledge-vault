"""Owner-declared project groups: the projects of one client read each other.

``KB_PROJECT_GROUPS`` ("acme=acme-api,acme-web;globex=globex,globex-fw") only tells
kbcore WHICH grant rows to write; it is never consulted at request time. The
authority is the rows themselves (Invariant 12): a machine token whose home project
(its rw grant) is a member gets a READ-ONLY grant on every other member, so
scope.project_predicate widens every read surface with no change to scope.py.
Writing stays per project, and nothing is re-filed.

Sibling rows are written only with INSERT ... ON CONFLICT DO NOTHING, never through
principals.grant(), whose DO UPDATE SET rw = EXCLUDED.rw would turn a home rw grant
into a read grant.
"""

import logging
from datetime import datetime
from functools import lru_cache

from pydantic import BaseModel

from kbcore import principal_activity, principals, project_tokens, scope
from kbcore.config import settings
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound

log = logging.getLogger(__name__)

UNKNOWN_GROUP = "project group not found"


class GrantRow(BaseModel):
    principal: str
    project: str
    last_seen: datetime | None = None


class GroupPlan(BaseModel):
    rows: list[GrantRow]


class GroupStatus(BaseModel):
    members: dict[str, int]
    tokens: list[str]
    drift: list[GrantRow]
    leftovers: list[GrantRow]
    dormant: list[principal_activity.Activity]
    activity: list[principal_activity.Activity]


def parse(raw: str) -> dict[str, frozenset[str]]:
    """Parse group declarations, reporting invalid segments by position only."""
    result: dict[str, frozenset[str]] = {}
    seen: set[str] = set()
    for position, segment in enumerate(raw.split(";"), 1):
        if not segment.strip():
            continue
        parts = segment.split("=")
        if len(parts) != 2:
            raise InvalidOperation(f"invalid project group at segment {position}")
        name = parts[0].strip()
        members = [member.strip() for member in parts[1].split(",")]
        if (
            not project_tokens._SLUG_RE.fullmatch(name)
            or any(not project_tokens._SLUG_RE.fullmatch(member) for member in members)
            or name in result
            or len(set(members)) < 2
            or len(set(members)) != len(members)
            or bool(seen.intersection(members))
        ):
            raise InvalidOperation(f"invalid project group at segment {position}")
        result[name] = frozenset(members)
        seen.update(members)
    return result


@lru_cache(maxsize=16)
def _groups(raw: str) -> dict[str, frozenset[str]]:
    return parse(raw)


def groups() -> dict[str, frozenset[str]]:
    return _groups(settings.kb_project_groups).copy()


def group_of(project: str) -> str | None:
    return next((name for name, members in groups().items() if project in members), None)


def siblings(project: str) -> frozenset[str]:
    name = group_of(project)
    return groups()[name] - {project} if name is not None else frozenset()


def _members(group: str) -> frozenset[str]:
    members = groups().get(group)
    if members is None:
        raise NotFound(UNKNOWN_GROUP)
    return members


def _token_grants(conn, members: frozenset[str]) -> dict[tuple[int, str], dict[str, bool]]:
    """All grants of the live machine tokens whose HOME is a member.

    The home is the project in the token's own name (``<project>@<machine>``) and
    must hold its rw grant: an extra rw grant the owner gave a token on a member
    does not make that token a member, so it never gets the group's reads.
    """
    rows = conn.execute(
        """SELECT p.id, p.name, g.project, g.rw
           FROM principals p JOIN principal_grants g ON g.principal_id = p.id
           WHERE p.kind = 'token' AND p.name LIKE '%%@%%'
             AND p.revoked_at IS NULL AND (p.expires_at IS NULL OR p.expires_at > now())
             AND EXISTS (SELECT 1 FROM principal_grants home
                         WHERE home.principal_id = p.id AND home.rw
                           AND home.project = split_part(p.name, '@', 1)
                           AND home.project = ANY(%s))""",
        (list(members),),
    ).fetchall()
    result: dict[tuple[int, str], dict[str, bool]] = {}
    for pid, name, project, rw in rows:
        result.setdefault((pid, name), {})[project] = rw
    return result


def _plan(conn, members: frozenset[str], *, remove: bool) -> list[tuple[int, str, str]]:
    rows = []
    for (pid, name), grants in _token_grants(conn, members).items():
        targets = members - {name.split("@", 1)[0]}
        for project in targets:
            if (remove and project in grants and not grants[project]) or (
                not remove and project not in grants
            ):
                rows.append((pid, name, project))
    return sorted(rows, key=lambda row: (row[1], row[2]))


def _leftovers(conn) -> list[tuple[int, str, str]]:
    """The reads of live machine tokens that today's list does not explain, as (id, token, project).

    A project that left a group, or a group that is gone, leaves its reads behind in both
    directions, and ``_plan`` looks only at today's members. A read that the owner gave by
    hand looks the same.
    """
    rows = conn.execute(
        """SELECT p.id, p.name, g.project
           FROM principals p JOIN principal_grants g ON g.principal_id = p.id
           WHERE p.kind = 'token' AND p.name LIKE '%%@%%' AND NOT g.rw
             AND p.revoked_at IS NULL AND (p.expires_at IS NULL OR p.expires_at > now())
             AND g.project <> split_part(p.name, '@', 1)
           ORDER BY p.name, g.project"""
    ).fetchall()
    return [row for row in rows if row[2] not in siblings(row[1].split("@", 1)[0])]


def _change(group: str, *, apply: bool, remove: bool, include_dormant: bool = False) -> GroupPlan:
    scope.require_owner("project groups")
    members = _members(group)
    with transaction() as conn:
        rows = _plan(conn, members, remove=remove)
        activity = {} if remove else principal_activity.last_seen(conn)
        if not remove and not include_dormant:
            rows = [row for row in rows if not principal_activity.is_dormant(activity.get(row[1]))]
        if apply:
            for pid, _, project in rows:
                if remove:
                    conn.execute(
                        "DELETE FROM principal_grants WHERE principal_id = %s "
                        "AND project = %s AND rw = false",
                        (pid, project),
                    )
                else:
                    conn.execute(
                        "INSERT INTO principal_grants (principal_id, project, rw) "
                        "VALUES (%s, %s, false) ON CONFLICT (principal_id, project) DO NOTHING",
                        (pid, project),
                    )
    if apply and rows:
        principals._clear_cache()
    return GroupPlan(
        rows=[
            GrantRow(principal=name, project=project, last_seen=activity.get(name))
            for _, name, project in rows
        ]
    )


def sync(group: str, *, apply: bool = False, include_dormant: bool = False) -> GroupPlan:
    """Plan or add missing sibling reads for live member tokens."""
    return _change(group, apply=apply, remove=False, include_dormant=include_dormant)


def unsync(group: str, *, apply: bool = False) -> GroupPlan:
    """Plan or remove the read grants between members (the rollback of :func:`sync`).

    An owner CLI action like principals.ungrant; automation never calls it
    (Invariant 5). It never touches an rw row. A read grant the owner gave by hand
    from one member to another looks the same as a synced one and goes too; the dry
    run lists every row first. Running servers follow within
    KB_PRINCIPAL_CACHE_TTL, as for ``kb principal ungrant``.
    """
    return _change(group, apply=apply, remove=True)


def prune(names: frozenset[str] = frozenset(), *, apply: bool = False) -> GroupPlan:
    """Plan or remove the reads that today's list does not explain, of ``names`` or of every token.

    An owner CLI action, like :func:`unsync`. It never touches an rw row.
    """
    scope.require_owner("project groups")
    with transaction() as conn:
        rows = [row for row in _leftovers(conn) if not names or row[1] in names]
        for pid, _, project in rows if apply else ():
            conn.execute(
                "DELETE FROM principal_grants WHERE principal_id = %s AND project = %s "
                "AND rw = false",
                (pid, project),
            )
    if apply and rows:
        principals._clear_cache()
    return GroupPlan(rows=[GrantRow(principal=name, project=project) for _, name, project in rows])


def status(group: str) -> GroupStatus:
    scope.require_owner("project groups")
    members = _members(group)
    with connect() as conn:
        counts = dict(
            conn.execute(
                "SELECT project, count(*) FROM items WHERE status = 'active' "
                "AND project = ANY(%s) GROUP BY project",
                (list(members),),
            ).fetchall()
        )
        tokens = sorted(name for _, name in _token_grants(conn, members))
        activity = principal_activity.last_seen(conn)
        dormant = [
            principal_activity.Activity(name=name, last_seen=activity.get(name))
            for name in tokens
            if principal_activity.is_dormant(activity.get(name))
        ]
        skipped = {row.name for row in dormant}
        drift = [row for row in _plan(conn, members, remove=False) if row[1] not in skipped]
        leftovers = [
            GrantRow(principal=name, project=project, last_seen=activity.get(name))
            for _, name, project in _leftovers(conn)
            if project in members or name.split("@", 1)[0] in members
        ]
    return GroupStatus(
        members={member: counts.get(member, 0) for member in sorted(members)},
        tokens=tokens,
        dormant=dormant,
        leftovers=leftovers,
        activity=[
            principal_activity.Activity(name=name, last_seen=activity.get(name)) for name in tokens
        ],
        drift=[
            GrantRow(principal=name, project=project, last_seen=activity.get(name))
            for _, name, project in drift
        ],
    )


def grant_sibling_reads(name: str, project: str, bound: frozenset[str] | None) -> None:
    """Give a newly issued token the reads of its group, within ``bound``.

    ``bound`` is None for the owner, else the issuer's own read set: a grantee never
    passes on a read it does not hold. A malformed map must not stop a machine from
    being set up, so it is logged and the token is born without sibling reads
    (``kb project group show`` then lists it as missing).
    """
    try:
        targets = siblings(project)
    except InvalidOperation as err:
        log.error("KB_PROJECT_GROUPS is malformed, no sibling reads for a new token: %s", err)
        return
    if bound is not None:
        targets = targets & bound
    if not targets:
        return
    try:
        with transaction() as conn:
            pid = principals._principal_id(conn, name)
            for target in sorted(targets):
                conn.execute(
                    "INSERT INTO principal_grants (principal_id, project, rw) "
                    "VALUES (%s, %s, false) ON CONFLICT (principal_id, project) DO NOTHING",
                    (pid, target),
                )
    except Exception:
        # The token is already live (and on rotation its predecessor revoked): failing
        # here would leave a credential nobody was shown. Issue it without the reads.
        log.exception("sibling reads for a new token failed; it is issued without them")
        return
    principals._clear_cache()
