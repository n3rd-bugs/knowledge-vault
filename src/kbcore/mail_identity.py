"""kbcore.mail_identity — session-mail addresses, who the caller is, and presence.

Split from :mod:`kbcore.mail` (which states the rules). Everything about WHO is here: the
address format, the caller's own address from its credential, whether a mailbox exists,
and when each session last looked at its mail.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

import psycopg

from kbcore import mail_pools, scope
from kbcore.config import settings
from kbcore.db import connect
from kbcore.errors import InvalidOperation

MAX_HOLD_SECONDS = 24 * 3600
# A waiting session checks far more often than this, so silence this long means it stopped.
LISTEN_GRACE_SECONDS = 120
# A claude.ai chat that acts for a mailbox (kbcore.mail_takeover): the kind of its principal,
# and the end of its name. No token can have a space in its name.
STAND_IN = "mail_stand_in"
VIA_APP = " via claude.ai"
APP_MARK = " (written in a claude.ai chat)"  # how people and sessions see it

_PART_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
# A token that can use mail: live, and allowed to WRITE its project. Its name is exactly
# <project>@<machine> (kbcore.project_tokens), which is what proves the machine.
_LIVE_TOKEN = (
    "p.kind = 'token' AND p.revoked_at IS NULL AND (p.expires_at IS NULL OR p.expires_at > now()) "
    "AND g.rw AND p.role = ANY(%(roles)s)"
)
_MAIL_ROLES = sorted(r for r, caps in scope.ROLE_CAPS.items() if scope.CAP_SAVE in caps)


@dataclass(frozen=True)
class Address:
    project: str
    machine: str
    label: str = ""

    def __str__(self) -> str:
        return "/".join(p for p in (self.project, self.machine, self.label) if p)

    @property
    def verified(self) -> str:
        """The part the KB token proves. The label is only what the session says it is."""
        return f"{self.project}/{self.machine}"

    @property
    def shown(self) -> str:
        """For people and sessions: what is proven, apart from what is only claimed."""
        claim = f' (says it is "{self.label}")' if self.label else ""
        return f"{self.verified}{claim}"


@dataclass(frozen=True)
class Peer:
    address: str
    last_seen_at: datetime | None
    listening: bool
    hold_seconds: int
    waiting: int = 0  # messages not done yet (owner overview only)
    purpose: str = ""  # what the session says it is there for


def parse_address(text: str) -> Address:
    parts = text.strip().split("/")
    if len(parts) not in (2, 3) or not all(_PART_RE.fullmatch(p) for p in parts):
        raise InvalidOperation("an address is project/machine or project/machine/label")
    return Address(*parts)


def whoami(project: str | None = None, label: str = "") -> Address:
    """The caller's own address, from its credential. Raises unless it may use mail."""
    p = scope.current()
    if p.kind == STAND_IN:
        me = parse_address(p.name.removesuffix(VIA_APP))
        if (project or me.project, label or me.label) != (me.project, me.label):
            raise InvalidOperation(f"this chat acts for {me} only")
        return me
    own, at, machine = p.name.rpartition("@")
    project = project or own
    if p.is_owner or p.kind != "token" or not at or own != project:
        raise InvalidOperation(
            "session mail needs this machine's own KB token for the project "
            "(<project>@<machine>). The master token, web logins and other tokens cannot use it, "
            "so that a message proves where it came from and never looks like the owner's."
        )
    scope.require_cap(scope.CAP_SAVE, "session mail")
    scope.assert_writable(project)
    parts = [project, machine, *([label] if label else [])]
    if not all(_PART_RE.fullmatch(part) for part in parts):
        raise InvalidOperation(
            "a project, machine or session name in an address is 1-63 letters, digits, dots, "
            "dashes or underscores, starting with a letter or digit"
        )
    if label.lower() == "owner":
        raise InvalidOperation("a session cannot call itself 'owner'")
    return Address(project, machine, label)


def over_app(column: str) -> str:
    """SQL for "written in a claude.ai chat"; ``column`` is a constant column name."""
    return f"(right({column}, {len(VIA_APP)}) = '{VIA_APP}')"


def has_mailbox(conn: psycopg.Connection, to: Address) -> bool:
    """A live read-write token for that machine, and for a label a session that used it."""
    live = conn.execute(
        "SELECT 1 FROM principals p JOIN principal_grants g ON g.principal_id = p.id "
        f"WHERE {_LIVE_TOKEN} AND g.project = %(p)s AND p.name = %(n)s",  # noqa: S608 — constant fragment
        {"roles": _MAIL_ROLES, "p": to.project, "n": f"{to.project}@{to.machine}"},
    ).fetchone()
    if live is None:
        return False
    if not to.label:
        return True
    return (
        conn.execute("SELECT 1 FROM mail_boxes WHERE address = %s", (str(to),)).fetchone()
        is not None
    )


def hub() -> str:
    """The one mailbox that every project can write to, and that can write to every project
    (KB_MAIL_HUB). Empty if there is none. It is an exact address: neither its project's other
    machines nor a session that adds a name of its own gets the same reach. A setting that is
    not project/machine counts as none."""
    address = settings.kb_mail_hub.strip()
    parts = address.split("/")
    return address if len(parts) == 2 and all(_PART_RE.fullmatch(p) for p in parts) else ""


def may_write(conn: psycopg.Connection, me: Address, to: Address) -> bool:
    """The mailbox ``to`` exists, and the two are of one project, or of two in a common pool,
    or one of them is the hub."""
    allowed = hub() in (str(me), str(to)) or to.project in mail_pools.reachable_projects(
        conn, me.project
    )
    return allowed and has_mailbox(conn, to)


def purpose_of(me: Address) -> str:
    """What this address says it is there for, or an empty string."""
    with connect() as conn:
        row = conn.execute("SELECT purpose FROM mail_boxes WHERE address = %s", (str(me),))
        return (row.fetchone() or ("",))[0]


def touch(conn: psycopg.Connection, me: Address, hold_seconds: int | None) -> None:
    """Record that this address is in use. ``hold_seconds``: None for a one-off look, 0 or
    more from a session that waits for mail, negative when that session stops waiting. A chat that
    acts for the mailbox changes nothing here: others must see whether the SESSION is there."""
    if scope.current().kind == STAND_IN:
        return
    if hold_seconds is not None and hold_seconds < 0:
        conn.execute(
            "UPDATE mail_boxes SET last_seen_at = now(), listening_until = NULL WHERE address = %s",
            (str(me),),
        )
        return
    hold = None if hold_seconds is None else min(hold_seconds, MAX_HOLD_SECONDS)
    conn.execute(
        """
        INSERT INTO mail_boxes (address, project, machine, label, hold_seconds, listening_until)
        VALUES (%(a)s, %(p)s, %(m)s, %(l)s, COALESCE(%(h)s::int, 0),
                CASE WHEN %(h)s::int IS NULL THEN NULL
                     ELSE now() + make_interval(secs => %(g)s) END)
        ON CONFLICT (address) DO UPDATE SET last_seen_at = now(),
            hold_seconds = COALESCE(%(h)s::int, mail_boxes.hold_seconds),
            listening_until = COALESCE(EXCLUDED.listening_until, mail_boxes.listening_until)
        """,
        {
            "a": str(me),
            "p": me.project,
            "m": me.machine,
            "l": me.label,
            "h": hold,
            "g": LISTEN_GRACE_SECONDS,
        },
    )


_PEER_COLS = (
    "b.address, b.last_seen_at, COALESCE(b.listening_until > now(), false), b.hold_seconds, "
    "0, b.purpose"
)


def peers(project: str | None = None, label: str = "") -> tuple[Address, list[Peer]]:
    """``(my address, every mailbox it can write to)``: those that have checked their mail,
    plus each machine that holds a token but has not looked yet. Seen last comes first, so a
    list that is too long to show loses its oldest end. The hub could write to every machine of
    every project, so its list leaves out those that have never looked."""
    me = whoami(project, label)
    with connect() as conn:
        who = {  # the same rule as may_write
            "all": str(me) == hub(),
            "reach": mail_pools.reachable_projects(conn, me.project),
            "hub": hub(),
            "hub_token": hub().replace("/", "@"),
            "roles": _MAIL_ROLES,
        }
        seen = [
            Peer(*r)
            for r in conn.execute(
                f"SELECT {_PEER_COLS} FROM mail_boxes b "  # noqa: S608 — constant columns
                "WHERE %(all)s OR b.project = ANY(%(reach)s) OR b.address = %(hub)s",
                who,
            ).fetchall()
        ]
        tokens = conn.execute(
            "SELECT g.project, p.name FROM principals p "
            "JOIN principal_grants g ON g.principal_id = p.id "
            f"WHERE {_LIVE_TOKEN} "  # noqa: S608 — constant fragment
            "AND (%(all)s OR g.project = ANY(%(reach)s) OR p.name = %(hub_token)s)",
            who,
        ).fetchall()
    pairs = [(proj, name.removeprefix(f"{proj}@")) for proj, name in tokens]
    # Only <project>@<machine> names are mailboxes; any other name is not shown at all.
    live = {
        f"{proj}/{machine}"
        for (proj, machine), (_, name) in zip(pairs, tokens, strict=True)
        if name != machine and _PART_RE.fullmatch(proj) and _PART_RE.fullmatch(machine)
    }
    known = {p.address for p in seen}
    # A mailbox whose machine lost its token cannot be read any more: leave it out.
    seen = [p for p in seen if "/".join(p.address.split("/")[:2]) in live]
    if not who["all"]:
        seen += [Peer(a, None, False, 0) for a in live - known]
    others = sorted((p for p in seen if p.address != str(me)), key=lambda p: p.address)
    others.sort(key=lambda p: p.last_seen_at.timestamp() if p.last_seen_at else 0, reverse=True)
    return me, others


def overview() -> list[Peer]:
    """Every mailbox with how many messages somebody still has to deal with (owner only, no
    contents). Includes one that has mail but has never been used: that mail is waiting unseen."""
    from kbcore.mail_message import CLOSES_ITSELF  # here, because it imports this module

    scope.require_owner("the mailbox overview")
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT a.address, b.last_seen_at, COALESCE(b.listening_until > now(), false),
                   COALESCE(b.hold_seconds, 0), count(m.id), COALESCE(b.purpose, '')
              FROM (SELECT address FROM mail_boxes
                    UNION SELECT to_address FROM mail_messages WHERE done_at IS NULL) a
              LEFT JOIN mail_boxes b ON b.address = a.address
              LEFT JOIN mail_messages m ON m.to_address = a.address AND m.done_at IS NULL
                                       AND NOT {CLOSES_ITSELF}
             GROUP BY a.address, b.last_seen_at, b.listening_until, b.hold_seconds, b.purpose
             ORDER BY a.address
            """  # noqa: S608 — constant fragment
        ).fetchall()
    return [Peer(*r) for r in rows]
