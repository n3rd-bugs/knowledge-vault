"""kbcore.lasting_fit — the arithmetic of kbcore.lasting: a line through the vectors, and its test.

Import it inside a function: it loads numpy, and ``kb`` runs at every prompt on this server.
"""

from __future__ import annotations

from typing import Any

import numpy as np

#: What keeps the regression from learning single notes by heart.
RIDGE = 3.0
#: For the figures the notes are split into so many parts, the same way at every run.
PARTS, SEED = 5, 1
SHARES = (10, 20, 30, 40, 50)


class Fit:
    """Lines learned from marked notes: the first from all of them, and one for each part, learned
    without the notes of that part. The figures come from the latter, each judging the marks of its
    own part, so no note is judged by a line that has seen it. ``marked`` is false for a note that
    no person marked: what is said about it are the words of a review batch. They only teach."""

    def __init__(self, vectors: list[bytes], lasting: list[bool], marked: list[bool]) -> None:
        self._rows = unit_rows(vectors)
        self._lasting, self._marked = np.array(lasting), np.array(marked)
        self._part = _parts(self._lasting, self._marked)
        without = [self._part != n for n in range(PARTS)]
        known = self._rows, self._lasting, self._marked
        found = [line(*known)]
        found += [line(*(each[some] for each in known)) for some in without]
        self.lines: list[list[float]] = [each.tolist() for each in found]

    def figures(self, floors: list[list[float]]) -> dict[str, Any]:
        """How well this does on marks: ``lasting`` and ``others`` say on how many of each kind.
        ``area``: how often a lasting note scores higher than another one. ``below``: for each
        share, how many lasting notes and how many others lie under its floor. ``floors`` are
        those of each line, for 1, 2, ... 50 percent. ``batches``: how many notes had only the
        word of a batch. Those are the most shown ones, and speak for no others."""
        areas, below = [], {share: [0, 0] for share in SHARES}
        for n in range(PARTS):
            mine = self._marked & (self._part == n)
            scores, lasting = self._rows[mine] @ np.array(self.lines[n + 1]), self._lasting[mine]
            areas.append(_area(scores[lasting], scores[~lasting]))
            for share in SHARES:
                low = scores < floors[n + 1][share - 1]
                below[share][0] += int((low & lasting).sum())
                below[share][1] += int((low & ~lasting).sum())
        judged = self._lasting[self._marked]
        return {
            "area": round(sum(areas) / PARTS, 4),
            "lasting": int(judged.sum()),
            "others": int((~judged).sum()),
            "batches": int((~self._marked).sum()),
            "below": [[share, *counts] for share, counts in below.items()],
        }


def unit_rows(vectors: list[bytes]) -> np.ndarray:
    """The vectors as ``vector_send`` writes them, one in a row, each scaled to length 1."""
    # Four bytes (the dimension and a spare), then the values, big-endian float4.
    values = np.frombuffer(b"".join(v[4:] for v in vectors), dtype=">f4")
    rows = values.reshape(len(vectors), -1).astype(np.float64)
    length = np.linalg.norm(rows, axis=1, keepdims=True)
    length[length == 0] = 1
    return rows / length


def line(rows: np.ndarray, lasting: np.ndarray, marked: np.ndarray) -> np.ndarray:
    """Where the lasting notes lie, seen from the others: a ridge regression of +1 and -1.

    The marks and the words of review batches have a centre each. Batches take the most shown
    notes first. With one centre, words that lean more to one side than the marks do would teach
    which notes are shown, and not which ones last."""
    z, t = rows.copy(), np.where(lasting, 1.0, -1.0)
    for source in (marked, ~marked):
        if len(np.unique(t[source])) == 2:
            z[source] -= z[source].mean(axis=0)
            t[source] -= t[source].mean()
        else:  # of one kind only, or none: it cannot tell the kinds apart
            z[source] = t[source] = 0
    notes, width = z.shape
    if notes < width:  # the smaller system of equations; the other one gives the same line
        found = z.T @ np.linalg.solve(z @ z.T + RIDGE * np.eye(notes), t)
    else:
        found = np.linalg.solve(z.T @ z + RIDGE * np.eye(width), z.T @ t)
    return found / np.linalg.norm(found)


def _parts(lasting: np.ndarray, marked: np.ndarray) -> np.ndarray:
    """The part of each note. Both kinds are spread evenly, the marks before the other notes, so
    that a mark stays in its part whatever the batches say."""
    rng, part = np.random.default_rng(SEED), np.empty(len(lasting), dtype=int)
    for source in (marked, ~marked):
        for kind in (lasting, ~lasting):
            notes = rng.permutation(np.flatnonzero(source & kind))
            part[notes] = np.arange(len(notes)) % PARTS
    return part


def _area(good: np.ndarray, other: np.ndarray) -> float:
    other = np.sort(other)
    lower = np.searchsorted(other, good, "left") + np.searchsorted(other, good, "right")
    return float(lower.mean() / 2 / len(other))  # a tie counts half
