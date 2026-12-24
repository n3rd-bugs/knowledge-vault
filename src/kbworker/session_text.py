"""kbworker.session_text — transcript bytes to text: the user/assistant prose a
transcript holds, line-safe windows, and session provenance.

Split from :mod:`kbworker.sessions` (mechanical move, 2026-12-22) to make room under the
300-line ratchet; nothing changed. :mod:`kbworker.sessions` re-imports every name, and a call
to a name that tests patch on :mod:`kbworker.sessions` goes through that module at call time,
so the patch still takes effect.
"""

from __future__ import annotations

import json
import os
from typing import Any

from kbcore.errors import InvalidOperation
from kbcore.unicode_safe import clean
from kbworker.session_records import record_text


def _text_windows(text: str, max_bytes: int) -> list[str]:
    """Split text into UTF-8 windows of at most ``max_bytes``, on line boundaries.

    A single line longer than the window is emitted alone (mid-line split —
    unavoidable, and the drain's line parser skips at most that one line).
    Raises when the total exceeds :data:`MAX_DELTA_BYTES`.
    """
    from kbworker import sessions

    if len(text.encode("utf-8")) > sessions.MAX_DELTA_BYTES:
        raise InvalidOperation(
            f"session delta exceeds the {sessions.MAX_DELTA_BYTES}-byte (1 GB) limit"
        )
    windows: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        n = len(line.encode("utf-8"))
        if n > max_bytes:
            # A single monster line: flush what we have, then hard-split it on
            # UTF-8-safe byte boundaries (a row must fit the queue's 1 MB cap).
            if current:
                windows.append("".join(current))
                current, size = [], 0
            windows.extend(sessions._hard_split(line, max_bytes))
            continue
        if size + n > max_bytes and current:
            windows.append("".join(current))
            current, size = [], 0
        current.append(line)
        size += n
    if current:
        windows.append("".join(current))
    return windows or [""]


def _hard_split(line: str, max_bytes: int) -> list[str]:
    """Byte-cap a single oversized line, never cutting inside a UTF-8 sequence."""
    data = line.encode("utf-8")
    out: list[str] = []
    i = 0
    while i < len(data):
        j = min(i + max_bytes, len(data))
        while j > i:  # back off to a codepoint boundary (≤3 continuation bytes)
            try:
                out.append(data[i:j].decode("utf-8"))
                break
            except UnicodeDecodeError:
                j -= 1
        i = j
    return out


def _message_text(obj: dict[str, Any], *, notices: bool = False) -> str:
    """The words in one transcript JSON object, without the tool noise."""
    from kbworker import sessions

    return record_text(obj, sessions._KEEP_ROLES, notices=notices)


def assemble_transcript(data: bytes, *, notices: bool = False) -> str:
    """Assemble what was said from a slice of a ``.jsonl`` transcript
    (:mod:`kbworker.session_records`).

    Unparseable lines (e.g. a partially written trailing line) are skipped, so
    a mid-write read simply yields less text rather than crashing. ``notices``: see
    :func:`~kbworker.session_records.record_text`.
    """
    from kbworker import sessions

    out: list[str] = []
    for line in data.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            # Decode to str before json.loads: handing raw bytes to json runs
            # json.detect_encoding() on the first 4 bytes, which mis-guesses
            # UTF-16/32 for a line with leading NULs (e.g. a corrupt/partial
            # write) and raises UnicodeDecodeError — NOT a JSONDecodeError, so it
            # would crash the whole ingest. Decoding as UTF-8 (the transcript's
            # real encoding) first sidesteps the sniffer; a garbage line then
            # fails as a normal JSONDecodeError and is skipped. So is one that no reader
            # takes: a number of 5,000 digits (ValueError), or nested 50,000 deep.
            obj = json.loads(line.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        text = sessions._message_text(obj, notices=notices)
        if text:
            out.append(text)
    # json.loads turns an orphaned "\ud83e" escape (a Node.js slice that split a
    # pair; JSON.stringify escapes the orphan) into a lone surrogate no UTF-8
    # encoder accepts. Cleaned HERE, so the model, the quote gate and the stored
    # raw all see the same U+FFFD (kbcore.unicode_safe); the queued JSONL is untouched.
    return clean("\n\n".join(out))


def _mostly_jsonl(text: str) -> bool:
    """True if the majority of non-empty lines parse as JSON — i.e. a real
    transcript, not prose that merely contains a stray JSON line."""
    # "\n" only: splitlines() also cuts at U+2028 and U+0085, which stand unescaped inside the
    # strings of a record, and a record cut in two does not parse.
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if not lines:
        return False
    parsed = 0
    for ln in lines:
        try:
            json.loads(ln)
            parsed += 1
        except (ValueError, TypeError, RecursionError):
            pass
    return parsed >= max(1, (len(lines) + 1) // 2)


def assemble_text(
    data: bytes | str,
    kind: str = "session",
    *,
    transcript: bool = False,
    notices: bool = False,
) -> str:
    """Text to extract from, for either a JSONL transcript OR a plain blob.

    ``kind='memory'`` is always treated as plain text. ``kind='session'`` uses
    JSONL assembly ONLY when the blob is actually mostly JSON lines — otherwise a
    prose 'session' (or a memory dump misrouted here) that happens to contain one
    message-shaped JSON line would collapse to that single line, silently
    dropping the rest (review finding).

    ``transcript`` says that the blob came from a session. If nothing was said in it, the
    result is empty: its raw lines are tool output, which is never mined. Other JSON lines
    (a submitted document) come back as they are.
    """
    from kbworker import sessions

    plain = (data if isinstance(data, str) else data.decode("utf-8", errors="replace")).strip()
    if kind == "memory" or not sessions._mostly_jsonl(plain):
        return plain
    raw = data.encode("utf-8") if isinstance(data, str) else data
    assembled = sessions.assemble_transcript(raw, notices=notices)
    return assembled if transcript or assembled.strip() else plain


def _session_provenance(repo: str | None, commit: str | None) -> dict[str, str]:
    """Git provenance for a session WINDOW, as meta — never a code_ref (§7.2, DATA-9).

    FIX 6 (audit 2026-07-26): this used to stamp ``{"repo": X, "path": "."}`` on
    every session item. A session spans a working tree, not one file, so the path
    was always ``.`` — a repo-ROOT anchor that RENDERS like a verifiable citation
    (``↳ repo@commit:.``, CodeRef.render) while pointing at nothing. 8+ items in
    the audited sample carried it. The repo/commit provenance is genuinely useful,
    so it survives as plain meta, which no surface presents as a code anchor.
    """
    out: dict[str, str] = {}
    if repo:
        out["session_repo"] = os.path.basename(repo.rstrip("/")) or repo
    if commit:
        out["session_commit"] = commit
    return out
