"""Nightly same-project deduplication and its deadline guard."""

import logging
from collections.abc import Callable

from kbcore import consolidation
from kbcore.config import settings
from kbcore.quote_rules import changed_fact
from kbworker.tail_ops import _note_stop

logger = logging.getLogger("kbworker.consolidate")


def _canonical_clusters(pairs: list[tuple[int, int, float]]) -> list[set[int]]:
    """Union-find the dedupe pairs into clusters of mutually-similar items."""
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        parent[find(a)] = find(b)

    for a, b, _ in pairs:
        union(a, b)
    clusters: dict[int, set[int]] = {}
    for node in parent:
        clusters.setdefault(find(node), set()).add(node)
    return [c for c in clusters.values() if len(c) > 1]


def _dedupe(project: str) -> int:
    """Step 1: collapse near-dupes to one canonical (oldest verified, else oldest).

    A confirmed note that has another number than the canonical one, or a "not" more or less,
    may correct it. Both stay, and the pair goes to the review queue, once."""
    pairs = consolidation.duplicate_pairs(project, settings.kb_dup_threshold)
    marked = 0
    for cluster in _canonical_clusters(pairs):
        ranks = consolidation.item_ranks(list(cluster))
        canonical = min(cluster, key=lambda i: ranks[i])
        for dup in cluster - {canonical}:
            if ranks[dup][0] == 0 and _another_fact(dup, canonical):
                consolidation.record_contradiction(min(dup, canonical), max(dup, canonical))
            elif consolidation.mark_duplicate(dup, canonical):
                marked += 1
    return marked


def _another_fact(a_id: int, b_id: int) -> bool:
    a, b = consolidation.item_pair_texts(a_id, b_id)
    return changed_fact("\n".join(a), "\n".join(b)) is not None


def dedupe_all(projects: list[str], stop: Callable[[], str | None] | None = None) -> int:
    """Step 1 over every project, asking ``stop`` before each project's scan.

    The scan grows with the square of the project (kbcore.lead_pairs: 15 seconds for the
    largest one in December 2026), so a run past its deadline must not start it. A project
    that is not reached is scanned on the next run. ``stop=None`` (an explicit run) scans all."""
    marked = 0
    for index, project in enumerate(projects):
        if stop is not None and (reason := stop()):
            _note_stop("duplicates_projects_deferred", reason, len(projects) - index)
            logger.warning("dedupe projects deferred to the next run: %s", projects[index:])
            break
        marked += _dedupe(project)
    return marked
