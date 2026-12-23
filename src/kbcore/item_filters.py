"""kbcore.item_filters — what a search or a timeline may be narrowed by (PLAN.md §5.4).

A type or a trust that does not exist is refused with the list of those that do. Compared like
any other value it matched nothing, and an empty answer reads as "the KB knows nothing of this".
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from kbcore import report_meta
from kbcore.errors import InvalidOperation
from kbcore.models import ITEM_TYPES

TRUSTS = ("verified", "unverified")


def check_types(types: Iterable[str]) -> None:
    for t in types:
        if t not in ITEM_TYPES:
            raise InvalidOperation(f"unknown type {t!r}; one of {', '.join(ITEM_TYPES)}")


def check_trust(trust: str) -> None:
    if trust not in TRUSTS:
        raise InvalidOperation(f"unknown trust {trust!r}; one of {', '.join(TRUSTS)}")


def no_match(**filters: str | list[str] | None) -> str:
    """What an empty search says.

    The vector leg has a nearest text for every question, so an empty answer is the work of the
    filters or of what the caller may read. The text names the filters and no more: a project
    that is hidden from the caller must look like one that does not exist.
    """
    given = [
        f"{name}={','.join(value) if isinstance(value, list) else value}"
        for name, value in filters.items()
        if value
    ]
    if not given:
        return "no results"
    text = f"no match with {', '.join(given)}; try without {'them' if len(given) > 1 else 'it'}"
    return " ".join(text.split())


def _filters(
    project: str | None,
    domain: str | None,
    type: str | None,
    tags: list[str] | None,
    statuses: list[str],
    as_of: datetime | None = None,
    summaries: bool = True,
) -> tuple[str, list[Any]]:
    # SAFETY: the returned `where` string is interpolated into SQL, so it must
    # only ever be assembled from the constant fragments below — every user
    # value travels in `params` (CLAUDE.md: parameterized SQL only).
    where = ["i.status = ANY(%s)"]
    params: list[Any] = [statuses]
    if project:
        where.append("i.project = %s")
        params.append(project)
    if domain:
        where.append("p.domain = %s")
        params.append(domain)
    if type:
        where.append("i.type = %s")
        params.append(type)
    if tags:
        where.append("i.tags @> %s")
        params.append(tags)
    if type != "report":
        # The nightly and weekly reports hold words from all over the KB, and one lands every
        # night: they came up for questions they do not answer.
        where.append(f"NOT {report_meta.OWN_REPORT_SQL}")
    if not summaries and type != "summary":
        where.append("i.type <> 'summary'")
    if as_of is not None:
        # Valid-time as_of (WP1): keep only facts whose interval covers T.
        # Half-open (valid_to exclusive); NULL bounds are unbounded. All legs
        # JOIN items i and inherit this, so they stay consistent.
        where.append(
            "(i.valid_from IS NULL OR i.valid_from <= %s)"
            " AND (i.valid_to IS NULL OR i.valid_to > %s)"
        )
        params.extend([as_of, as_of])
    return " AND ".join(where), params
