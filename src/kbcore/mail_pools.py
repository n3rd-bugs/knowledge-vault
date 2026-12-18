"""kbcore.mail_pools — which projects may exchange session mail (owner config).

Sessions of ONE project can always write to each other: their KB token already grants
them that project. Sessions of two DIFFERENT projects can do so only while the owner
keeps both projects in a common pool. Pools do not chain: A-B in one pool and B-C in
another does not let A reach C.

A pool is AUTHORIZATION CONFIG, never knowledge — the structural parallel of
``principals.grant``. Every write here is owner-only, whoever the caller is (the web UI
is the only surface that offers it). See ADVERSARIAL_REVIEW.md Amendment A11-4.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

import psycopg

from kbcore import scope
from kbcore.db import connect, transaction
from kbcore.errors import InvalidOperation, NotFound

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,62}")
_OWNER_WHAT = "session-mail pools"


@dataclass(frozen=True)
class Pool:
    id: int
    name: str
    created_at: datetime
    projects: tuple[str, ...] = field(default_factory=tuple)


def list_pools() -> list[Pool]:
    """Every pool with its projects, by name (owner only)."""
    scope.require_owner(_OWNER_WHAT)
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.name, p.created_at,
                   COALESCE(array_agg(m.project ORDER BY m.project)
                            FILTER (WHERE m.project IS NOT NULL), '{}')
              FROM mail_pools p LEFT JOIN mail_pool_projects m ON m.pool_id = p.id
             GROUP BY p.id ORDER BY lower(p.name)
            """
        ).fetchall()
    return [Pool(id=r[0], name=r[1], created_at=r[2], projects=tuple(r[3])) for r in rows]


def create_pool(name: str) -> int:
    """Create an empty pool and return its id."""
    scope.require_owner(_OWNER_WHAT)
    name = " ".join(name.split())
    if not _NAME_RE.fullmatch(name):
        raise InvalidOperation(
            "a pool name is 1-63 letters, digits, spaces, dots, dashes or underscores, "
            "starting with a letter or digit"
        )
    with transaction() as conn:
        row = conn.execute(
            "INSERT INTO mail_pools (name) VALUES (%s) ON CONFLICT (name) DO NOTHING RETURNING id",
            (name,),
        ).fetchone()
    if row is None:
        raise InvalidOperation(f"a pool named {name!r} already exists")
    return int(row[0])


def delete_pool(pool_id: int) -> None:
    """Delete a pool. Messages already sent stay where they are."""
    scope.require_owner(_OWNER_WHAT)
    with transaction() as conn:
        if conn.execute("DELETE FROM mail_pools WHERE id = %s", (pool_id,)).rowcount == 0:
            raise NotFound(f"pool {pool_id} does not exist")


def add_project(pool_id: int, project: str) -> None:
    """Put an EXISTING project in a pool (idempotent)."""
    scope.require_owner(_OWNER_WHAT)
    with transaction() as conn:
        if conn.execute("SELECT 1 FROM mail_pools WHERE id = %s", (pool_id,)).fetchone() is None:
            raise NotFound(f"pool {pool_id} does not exist")
        if conn.execute("SELECT 1 FROM projects WHERE name = %s", (project,)).fetchone() is None:
            raise NotFound(f"project {project!r} does not exist")
        conn.execute(
            "INSERT INTO mail_pool_projects (pool_id, project) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING",
            (pool_id, project),
        )


def remove_project(pool_id: int, project: str) -> None:
    """Take a project out of a pool (idempotent)."""
    scope.require_owner(_OWNER_WHAT)
    with transaction() as conn:
        conn.execute(
            "DELETE FROM mail_pool_projects WHERE pool_id = %s AND project = %s",
            (pool_id, project),
        )


def reachable_projects(conn: psycopg.Connection, project: str) -> list[str]:
    """``project`` itself plus every project that shares a pool with it.

    Not owner-only: kbcore.mail asks this for the CALLER's own project, after the
    caller's right to that project has been checked.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT b.project FROM mail_pool_projects a
          JOIN mail_pool_projects b ON b.pool_id = a.pool_id
         WHERE a.project = %s
        """,
        (project,),
    ).fetchall()
    return sorted({project, *(r[0] for r in rows)})
