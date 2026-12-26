"""kbcore.report_meta — what a NON-OWNER reads of an item's meta, above all of the machine's own
reports, and which items those are (search leaves them out, kbcore.item_filters).

A note that a model took from a session keeps the line of the session that it rests on. That
line is somebody's own words: it is for whoever judges the note (CAP_REVIEW_READ), and a read
share does not show it. An answer of the owner keeps its line: the title and the body say the
same, and without it nobody is told whose words they are (:mod:`kbcore.badge`).

THE GAP (E2 fix-round review H1): the nightly consolidation report (project
kb-system, type 'report', ``meta.consolidation``; ``kbworker.run_report``)
stores the run's WHOLE counts dict as meta — per-case eval telemetry keyed by
golden query text, the ids / types / trust of items in projects the reader may
not see, fleet maps keyed by project and box names. ``GET /api/items/{id}`` and
``GET /api/timeline`` returned it unprojected to any principal with a
kb-system read grant (a box's ``kbg_`` token): a cross-project id oracle past
the walls :func:`kbcore.items.get_item` builds (relations, the supersede
pointer), and the payload master's 305d496 made owner-only on ``GET
/api/consolidate``.

The weekly report (``meta.weekly_report``; ``kbworker.weekly``) keeps the words of the
most missed searches of all projects in its meta, so the same rule covers it.

THE RULE: the OWNER reads everything. Anyone else reads such a report's meta
reduced to :func:`body_scalars` — the ``- key: value`` lines its BODY carries
(kbworker.run_report writes the body from the same function) plus the
``consolidation`` flag, so a grantee learns nothing the body does not say.
Robust to new keys: a nested value is withheld whatever it is named.

THE BODY IS SEARCH VOCABULARY (E2 final reviews FB-1, F1; since 2026-12-23 only for
a search that asks for type 'report', the others leave these reports out): every body line
is chunked and indexed, and one report lands every night, so a key-name word or a
value a report carries becomes a keyword candidate for any query that shares
it — one RARE lexeme is enough for the OR fallback to admit an item
(kbcore.search_legs). E2's embed identity (model, configured and serving
hosts, runtime, prefix sha, device) and its floors shared lexemes with nine
golden cases (index-only census); its other scalars (run start, echo skips,
epoch close, error statuses) shared none today but would at the next golden
edit. So E2 adds NO body line: every scalar it introduced matches
:data:`BODY_EXCLUDED_PREFIXES` and lives in meta only — read it as the owner
(``GET /api/items/{id}``, SQL) or in the journald "consolidation done" line.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from kbcore import badge, scope

REPORT_PROJECT = "kb-system"  # where kbworker files both reports
# Which items they are: by the mark in their meta AND the type. Deep search and people save
# reports too, without a mark; a topic summary carries ``consolidation`` as well.
OWN_REPORT_MARKS = ("consolidation", "weekly_report")
#: The same as a condition on ``items i``.
OWN_REPORT_SQL = (
    "(i.type = 'report' AND "
    """(i.meta @> '{"consolidation": true}' OR i.meta @> '{"weekly_report": true}'))"""
)
# Scalar keys kept out of the indexed body (module docstring) — every scalar E2
# added: the embed identity (eval_embed_*), the floors (eval_floor_hit_at_5 /
# eval_floor_mrr / eval_floors_at_defaults), the echo-skip count, the epoch-close
# keys, the two error statuses and the run's start stamp — and, for the same reason,
# the figures for the first three hits and for the group variant, and the searches of the last
# day that found little. No earlier key matches.
BODY_EXCLUDED_PREFIXES = (
    "eval_embed_",
    "eval_floor",
    "eval_echo_",
    "eval_regression_epoch_",
    "eval_persistence_",
    "eval_replay_",
    "eval_hit_at_3",
    "eval_mrr_at_3",
    "eval_group_",
    "search_misses_24h",
    "search_misses_thin_24h",
    "recall_top",  # None in a week without recall
    "run_started_at",
)


#: What a session's own words stand in (kbworker.session_mint).
VERBATIM = ("quote", "quote_repair")


def body_scalars(meta: Mapping[str, Any]) -> dict[str, Any]:
    """The entries a nightly report's indexed BODY carries: the scalars, minus
    :data:`BODY_EXCLUDED_PREFIXES`. Nested values (per-case telemetry keyed by
    golden query text, id lists, fleet maps) live in meta only."""
    return {
        k: v
        for k, v in meta.items()
        if not isinstance(v, dict | list | tuple) and not k.startswith(BODY_EXCLUDED_PREFIXES)
    }


def visible_meta(meta: Any, project: str, item_type: str) -> dict[str, Any]:
    """``meta`` (a dict, else ``{}``) as the CURRENT principal may read it."""
    meta = meta if isinstance(meta, dict) else {}
    if not scope.current().has_cap(scope.CAP_REVIEW_READ) and badge.said_by(meta) is None:
        meta = {key: value for key, value in meta.items() if key not in VERBATIM}
    if (
        scope.current().is_owner
        or project != REPORT_PROJECT
        or item_type != "report"
        or not any(meta.get(mark) is True for mark in OWN_REPORT_MARKS)
    ):
        return meta
    return body_scalars(meta)
