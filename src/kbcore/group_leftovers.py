"""kbcore.group_leftovers — grants between projects that no group explains any more.

``KB_PROJECT_GROUPS`` only says which read grants :mod:`kbcore.project_groups` writes. When a
project leaves a group, or a group is deleted, the reads stay in both directions, and nothing
that looks at today's members can see them. This module looks at the grants instead.
"""

from __future__ import annotations

from kbcore import principals, scope
from kbcore.db import transaction
from kbcore.project_groups import GrantRow, GroupPlan, siblings


def unexplained(conn, *, rw: bool) -> list[tuple[int, str, str]]:
    """Grants of live machine tokens that today's list does not explain: (id, token, project).

    A read that the owner gave by hand looks the same as one that a group left behind. A write
    grant is always the owner's own act. As for the groups, a machine token is one that writes
    to the project in its name, so a person's token called ``alice@example.com`` is not one.
    """
    rows = conn.execute(
        """SELECT p.id, p.name, g.project
           FROM principals p JOIN principal_grants g ON g.principal_id = p.id
           JOIN principal_grants home ON home.principal_id = p.id AND home.rw
                AND home.project = split_part(p.name, '@', 1)
           WHERE p.kind = 'token' AND p.name LIKE '%%@%%' AND g.rw = %s
             AND p.revoked_at IS NULL AND (p.expires_at IS NULL OR p.expires_at > now())
             AND g.project <> home.project
           ORDER BY p.name, g.project""",
        (rw,),
    ).fetchall()
    return [row for row in rows if row[2] not in siblings(row[1].split("@", 1)[0])]


def prune(names: frozenset[str] = frozenset(), *, apply: bool = False) -> GroupPlan:
    """Plan or remove the reads that today's list does not explain, of ``names`` or of every token.

    An owner CLI action, like ``project_groups.unsync``. It never touches an rw row.
    """
    scope.require_owner("project groups")
    with transaction() as conn:
        rows = [row for row in unexplained(conn, rw=False) if not names or row[1] in names]
        for pid, _, project in rows if apply else ():
            conn.execute(
                "DELETE FROM principal_grants WHERE principal_id = %s AND project = %s "
                "AND rw = false",
                (pid, project),
            )
    if apply and rows:
        principals._clear_cache()
    return GroupPlan(rows=[GrantRow(principal=name, project=project) for _, name, project in rows])
