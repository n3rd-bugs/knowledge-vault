"""kbcore.lead_pairs — which notes of a project are near each other, for the two nightly scans.

Every active note is compared with every other one of its project by the cosine of their first
chunks. 34,000 notes make 580 million pairs. As a join in Postgres that took 18 to 57 minutes a
night for the duplicates and up to 27 more for the contradictions (December 2026), and the
graphics card waited: each comparison fetched both vectors from their side table again.

numpy multiplies the whole matrix instead, 15 seconds for the same project on one core. It only
PROPOSES: a pair that comes within :data:`SLACK` of the limit goes back to Postgres, which compares
the two as before and decides. So the answer is that of the join, value for value and in the same
order (tests/test_lead_pairs.py compares the two).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from kbcore.config import settings
from kbcore.db import connect

if TYPE_CHECKING:
    import numpy as np

#: More than the rounding of both sides together can move a cosine (each at most 0.0001 over 1,024
#: dimensions in float32), so no pair that Postgres would take is missing among the proposed ones.
SLACK = 1e-3
ROWS_AT_ONCE = 1024  # 140 MB of products for 34,000 notes
PAIRS_AT_ONCE = 100_000  # in one question to Postgres

_LEADS = """
SELECT i.id, vector_send(c.embedding)
FROM items i JOIN chunks c ON c.item_id = i.id AND c.ord = 0
WHERE i.project = %(project)s AND i.status = 'active' AND i.type NOT IN ('summary', 'report')
  AND i.meta->>'said_by' IS NULL
  AND c.embedding IS NOT NULL AND c.embed_model = %(model)s
ORDER BY i.id
"""

_DECIDE = """
SELECT ia.id, ib.id, 1 - (ca.embedding <=> cb.embedding) AS sim
FROM unnest(%(left)s::bigint[], %(right)s::bigint[]) AS p(a, b)
JOIN items ia ON ia.id = p.a AND ia.status = 'active'
JOIN items ib ON ib.id = p.b AND ib.status = 'active'
JOIN chunks ca ON ca.item_id = ia.id AND ca.ord = 0 AND ca.embed_model = %(model)s
JOIN chunks cb ON cb.item_id = ib.id AND cb.ord = 0 AND cb.embed_model = %(model)s
WHERE (1 - (ca.embedding <=> cb.embedding)) >= %(low)s
  AND (1 - (ca.embedding <=> cb.embedding)) < %(high)s
"""

# The smaller id comes first in a pair, here and in record_pair_judgement. Matching on
# embed_model is what makes a re-embed re-open every pair (migration 017).
_UNJUDGED = """
  AND NOT EXISTS (
      SELECT 1 FROM contradiction_judgements cj
      WHERE cj.a_id = ia.id AND cj.b_id = ib.id AND cj.embed_model = %(model)s
  )
"""


def lead_pairs(
    project: str,
    low: float,
    high: float,
    *,
    skip_judged: bool = False,
    limit: int | None = None,
) -> list[tuple[int, int, float]]:
    """Pairs of active items whose lead-chunk cosine is in ``[low, high)``, the nearest first
    (pass ``high`` > 1.0 for no upper bound). Only embeddings of the current model (DATA-3).

    Consolidation OUTPUT (``summary``/``report``) is excluded: it is not source knowledge to be
    re-consolidated, and nightly reports, near-identical boilerplate at ~0.98 cosine, would
    collapse into each other and take the audit trail with them. So is what the owner said
    himself (``meta.said_by``, :mod:`kbcore.answers`): no model folds or retires his words.

    ``skip_judged`` drops pairs already recorded in ``contradiction_judgements`` at the current
    embed model: the contradiction step pays one model call per pair. ``limit`` bounds the
    returned pairs; a capped run spends its budget on the nearest, most likely ones.
    """
    params: dict[str, Any] = {"project": project, "model": settings.kb_embed_model}
    with connect() as conn, conn.cursor(binary=True) as cur:
        rows = cur.execute(_LEADS, params).fetchall()
    if len(rows) < 2:
        return []
    ids, left, right = _propose(rows, low - SLACK)

    sql = [_DECIDE, _UNJUDGED if skip_judged else "", "ORDER BY sim DESC, ia.id, ib.id"]
    params |= {"low": low, "high": high}
    if limit is not None:
        sql.append("LIMIT %(limit)s")
        params["limit"] = max(0, int(limit))
    pairs: list[tuple[int, int, float]] = []
    with connect() as conn:
        for at in range(0, len(left), PAIRS_AT_ONCE):
            params["left"] = ids[left[at : at + PAIRS_AT_ONCE]].tolist()
            params["right"] = ids[right[at : at + PAIRS_AT_ONCE]].tolist()
            found = conn.execute("\n".join(sql), params).fetchall()
            pairs += [(a, b, float(sim)) for a, b, sim in found]
    pairs.sort(key=lambda pair: (-pair[2], pair[0], pair[1]))
    return pairs if limit is None else pairs[: params["limit"]]


def _propose(
    rows: list[tuple[int, bytes]], low: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The ids, and the row numbers (left < right) of the pairs with a cosine of ``low`` or more."""
    # One core is enough, and numpy would take all of them. An operator's own value wins.
    # Imported here: `kb` runs at every prompt on this server and must not wait for it.
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    import numpy as np

    ids = np.array([item_id for item_id, _ in rows], dtype=np.int64)
    # vector_send: two int16 (the dimension and a spare), then the values, big-endian float4
    matrix = np.empty((len(rows), (len(rows[0][1]) - 4) // 4), dtype=np.float32)
    for n, (_, raw) in enumerate(rows):
        matrix[n] = np.frombuffer(raw, dtype=">f4", offset=4)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1  # a vector of zeros is near nothing
    matrix /= norms

    lefts, rights = [], []
    for start in range(0, len(matrix), ROWS_AT_ONCE):
        products = matrix[start : start + ROWS_AT_ONCE] @ matrix[start:].T
        left, right = np.nonzero(products >= low)
        later = right > left  # each pair once, and no note with itself
        lefts.append(left[later] + start)
        rights.append(right[later] + start)
    return ids, np.concatenate(lefts), np.concatenate(rights)
