"""Invented conflicts for the tests of the triage (test_review_pairs.py and its neighbour)."""

from __future__ import annotations

import re
from pathlib import Path

from kbcore import db
from kbcore.review import queue_review
from tests.review_batch_notes import kb_review, note, row

ALL = ("verdicts", "--all", "--by", "sonnet")


def conflict(a: int, b: int, *beside: int) -> int:
    """An open pair as the nightly pass leaves it: its queue id."""
    evidence = [{"item_id": item, "side": "neither"} for item in beside]
    return queue_review(a, "contradiction", {"a_id": a, "b_id": b, "evidence": evidence})


def pair(tag: str, **kwargs) -> tuple[int, int, int]:
    """Two notes that contradict each other: (queue id of the pair, a, b)."""
    a, b = note(f"{tag}-a", **kwargs)[0], note(f"{tag}-b", **kwargs)[0]
    return conflict(a, b), a, b


def files(output: str) -> dict[str, tuple[Path, Path]]:
    """The batches of pairs in an output: code -> its text and the place for its answer."""
    found = re.findall(
        r"^batch ([0-9a-f]{6}): \d+ pairs? of conflicting notes\ntext: (.+)\nanswer: (.+)$",
        output,
        re.M,
    )
    return {code: (Path(text), Path(reply)) for code, text, reply in found}


def drawn(*argv: str) -> tuple[str, Path, Path]:
    """The one batch of pairs of a go: its code, its text, the place for its answer."""
    ((code, (text, reply)),) = files(kb_review("batch", "--all", *argv)).items()
    return code, text, reply


def judged(code: str, reply: Path, words: dict[int, str]) -> None:
    """Write an answer: the words by queue id."""
    lines = [f"{row(qid)[1]['batches'][code]['n']} {word}" for qid, word in words.items()]
    reply.write_text("\n".join([f"batch {code}", *lines]) + "\n")


def word(preview: str) -> str:
    return re.search(r"--all --by sonnet --apply --check ([0-9a-f]{8})$", preview, re.M).group(1)


def carried_out(words: dict[int, str]) -> tuple[str, str]:
    """Hand out the open pairs in one batch, judge it and carry it out: its code and the report."""
    code, _text, reply = drawn()
    judged(code, reply, words)
    return code, kb_review(*ALL, "--apply", "--check", word(kb_review(*ALL)))


def heir(item: int) -> tuple[str, int | None, str | None]:
    with db.connect() as conn:
        return conn.execute(
            "SELECT status, superseded_by, supersede_reason FROM items WHERE id = %s", (item,)
        ).fetchone()


def own_row(item: int) -> int:
    """The queue id of the row that asks about the note itself."""
    with db.connect() as conn:
        return conn.execute(
            "SELECT id FROM review_queue WHERE item_id = %s AND reason = 'unverified_extraction'",
            (item,),
        ).fetchone()[0]


def change(sql: str, *values: object) -> None:
    """What no function of the KB does, such as a note from another year."""
    with db.transaction() as conn:
        conn.execute(sql, values)
