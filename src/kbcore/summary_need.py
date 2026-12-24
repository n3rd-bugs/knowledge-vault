"""kbcore.summary_need — which topics are worth a new summary tonight (PLAN.md §7.3 step 5).

Every topic with three new notes used to get one: 620 on 2026-12-23, in three hours of the
graphics card, while the steps behind them did not run. Of 5,457 summaries 66 were ever opened.
So a summary is written again when it matters (owner, 2026-12-23): somebody read it, or its
notes changed a lot. A first summary was read by nobody, so it waits for enough notes too.

What counts as a change: a note that came after the summary, and one of its sources that was
rejected or replaced since, because the summary still states what that note said. A source that
turned out to be a duplicate lives on in its copy and is none. Neither is one that the archive
took for its age: the summary is what is left of it, and a new one could no longer tell it.

A topic with too few notes left gets no new summary; :func:`retire_summary` looks at the old one.
"""

from __future__ import annotations

from datetime import datetime

from kbcore import items
from kbcore.config import settings
from kbcore.db import connect
from kbcore.search_rank import COLLAPSE_PARITY_SUFFIX

# meta keys that disqualify an item from FEEDING a summary (audit 2026-07-26).
SUMMARY_EXCLUDING_META = ("unresolved_refs", "aspirational")
#: Why :func:`kbcore.consolidation.archive_stale` took a note (``meta.archived.reason``). The
#: status alone does not tell it from one that somebody rejected.
UNUSED = "auto: unused"
#: What the session hooks ask at every prompt. A summary that came up there was read by nobody.
HOOK_TOOLS = ("rest.search", "rest.recall")


def tags_needing_summary(since: datetime | None, min_new: int = 3) -> list[tuple[str, str, int]]:
    """``(project, tag, changes)`` of the topics to summarize, those that somebody read first,
    then the ones with the most changes.

    A read topic needs ``min_new`` changes, any other one ``kb_summary_new_notes`` and half as
    many as its summary has sources. With that setting at 0 ``min_new`` is enough for all.
    One replaced source is enough for a summary that was read and is in use, because search
    shows it next to the correction. But a new one is written from the notes in use only, so
    not when the archive has taken another source: one correction must not cost the rest.

    REVIEW #6 (the lossy-deferral bug): need is derived from the DATA, never from the time of
    the last run (``since`` rides along for the call surface only): a topic that a night did not
    reach is found again. The mark is the topic's newest ``type='summary'`` item of ANY status;
    a superseded one still proves that the pass ran. Summaries and reports never feed a topic,
    and neither does an item with one of :data:`SUMMARY_EXCLUDING_META` (H8a), so that what is
    selected can also be written.
    """
    del since
    with connect() as conn:
        rows = conn.execute(
            """
            WITH last AS (
                SELECT DISTINCT ON (project, meta->>'topic')
                       id, project, meta->>'topic' AS tag, created_at AS mark, status,
                       CASE jsonb_typeof(meta->'source_ids') WHEN 'array'
                            THEN meta->'source_ids' ELSE '[]'::jsonb END AS sources
                  FROM items
                 WHERE type = 'summary' AND meta->>'topic' IS NOT NULL
                 ORDER BY project, meta->>'topic', created_at DESC, id DESC
            ), gone AS (
                SELECT last.id, count(*) AS n,
                       count(*) FILTER (WHERE i.status = 'superseded') AS replaced,
                       count(*) FILTER (WHERE i.status = 'archived'
                           AND i.meta->'archived'->>'reason' = %(unused)s) AS unused
                  FROM last, jsonb_array_elements_text(last.sources) AS src(id)
                  JOIN items i ON i.id = src.id::bigint
                 WHERE i.status IN ('superseded', 'archived')
                 GROUP BY last.id
            ), seen AS (
                SELECT DISTINCT item_id FROM access_log
                 WHERE tool <> ALL(%(hooks)s) AND tool NOT LIKE %(folded)s
            ), fresh AS (
                SELECT t.project, t.tag, count(*) AS n
                  FROM (
                      SELECT i.project, unnest(i.tags) AS tag, i.created_at
                        FROM items i
                       WHERE i.status = 'active' AND i.type NOT IN ('summary', 'report')
                         AND NOT jsonb_exists_any(COALESCE(i.meta, '{}'::jsonb), %(excl)s)
                  ) t
                  LEFT JOIN last ON last.project = t.project AND last.tag = t.tag
                 WHERE last.mark IS NULL OR t.created_at > last.mark
                 GROUP BY t.project, t.tag
            ), topic AS (
                SELECT COALESCE(last.project, fresh.project) AS project,
                       COALESCE(last.tag, fresh.tag) AS tag,
                       COALESCE(fresh.n, 0) + COALESCE(gone.n - gone.unused, 0) AS changes,
                       COALESCE(jsonb_array_length(last.sources), 0) AS sources,
                       seen.item_id IS NOT NULL AS was_read,
                       last.status = 'active' AND gone.replaced > 0 AND gone.unused = 0 AS outdated
                  FROM last
                  FULL JOIN fresh ON fresh.project = last.project AND fresh.tag = last.tag
                  LEFT JOIN gone ON gone.id = last.id
                  LEFT JOIN seen ON seen.item_id = last.id
            )
            SELECT project, tag, changes FROM topic
             WHERE (was_read AND outdated) OR (changes >= %(min)s
               AND (was_read OR %(many)s = 0 OR changes >= GREATEST(%(many)s, sources / 2.0)))
             ORDER BY was_read DESC, changes DESC, project, tag
            """,
            {
                "min": min_new,
                "unused": UNUSED,
                "many": max(0, settings.kb_summary_new_notes),
                "excl": list(SUMMARY_EXCLUDING_META),
                "hooks": list(HOOK_TOOLS),
                "folded": f"%{COLLAPSE_PARITY_SUFFIX}",
            },
        ).fetchall()
    return [(project, tag, int(n)) for project, tag, n in rows]


def retire_summary(project: str, tag: str) -> bool:
    """Take the topic's summary out of use when some of its sources were turned down.

    For a topic with too few notes left for a new one. The summary stays when the archive took
    a source for its age, because it is what is left of that note. Otherwise nothing is lost
    with it: each source is in use, lives on in its copy or its correction, or was rejected.
    A verified summary is not touched.
    """
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT s.id FROM items s
              JOIN sources origin ON origin.id = s.source_id AND origin.trust <> 'verified'
             CROSS JOIN LATERAL jsonb_array_elements_text(
                   CASE jsonb_typeof(s.meta->'source_ids') WHEN 'array'
                        THEN s.meta->'source_ids' ELSE '[]'::jsonb END) AS src(id)
              JOIN items i ON i.id = src.id::bigint AND i.status IN ('superseded', 'archived')
             WHERE s.project = %(project)s AND s.type = 'summary' AND s.status = 'active'
               AND s.meta->>'topic' = %(tag)s
             GROUP BY s.id
            HAVING count(*) FILTER (WHERE i.status = 'archived'
                                      AND i.meta->'archived'->>'reason' = %(unused)s) = 0
            """,
            {"project": project, "tag": tag, "unused": UNUSED},
        ).fetchall()
    for (item_id,) in rows:
        items.archive_item(item_id, reason="its notes were turned down")
    return bool(rows)
