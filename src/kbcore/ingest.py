"""kbcore.ingest — idempotent ingest pipeline, one transaction (PLAN.md §5.1).

normalize → scrub → hash → upsert projects → upsert sources (dup ⇒ no-op) →
insert item → chunk → embed → insert chunks. Original file/session/git content
is stored zstd-compressed under KB_RAW (OPS-4).
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import psycopg
import zstandard
from psycopg.types.json import Jsonb

from kbcore import chunk as chunk_mod
from kbcore import embed as embed_mod
from kbcore import entities as entities_mod
from kbcore import scope
from kbcore.config import settings
from kbcore.db import transaction
from kbcore.errors import InvalidOperation
from kbcore.models import ITEM_STATUSES, ITEM_TYPES, SOURCE_KINDS, CodeRef
from kbcore.scrub import merge_redactions, scrub, scrub_tree


def _as_utc(dt: datetime | None) -> datetime | None:
    """Invariant 7: a naive datetime is assumed UTC; an aware one passes through.

    Centralizes the tz guarantee at the single write point, so a naive value from
    any surface (e.g. a pydantic-parsed bare date) still lands tz-aware.
    """
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def normalize(text: str) -> str:
    """Unify newlines, strip BOM and outer whitespace. Bodies are stored normalized."""
    return text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff").strip()


def normalize_title(title: str) -> str:
    """Titles are single-line: collapse all whitespace runs to one space.

    Also keeps the ``sha256(title\\n\\ntitle-body)`` dedupe key unambiguous \u2014 a
    newline-bearing title could otherwise alias a different (title, body)
    pair (review finding).
    """
    return " ".join(title.split())


def content_hash(
    title: str,
    body: str,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
) -> str:
    """sha256 over normalized title+body — the source-level dedupe key (DATA-1).

    In a bitemporal model identical text over a DIFFERENT validity interval is a
    DISTINCT assertion (a recurring outage, a config state that came back), so the
    canonical-UTC interval is folded into the key WHEN either bound is set.

    The fold is INJECTIVE: the interval is combined with the sha256 DIGEST of the
    base (a fixed 64-hex string), not appended as plaintext. Appending literal
    ``\\n\\nvalid:<iso>..`` text let a crafted body ENDING in that string collide
    with a genuine interval-bearing save (dedupe misdirection, review finding) —
    the same aliasing class ``normalize_title`` closed for titles. Forging the key
    now requires a sha256 preimage of the base, not a printable suffix.

    Content with no interval keeps the pre-WP1 hash EXACTLY (``sha256(title\\n\\n
    body)``), so existing interval-less rows and ingest idempotency are untouched
    (Invariant 3). NOTE (transition window): interval-bearing rows written between
    WP1 c99d173 and the earlier plaintext-fold patch carry pre-interval hashes and,
    like rows written under that intermediate fold, differ from this scheme — a
    one-off operator backfill (recompute + UPDATE sources.content_hash for rows
    with a non-NULL interval) reconciles them; there is no in-code migration since
    the DB is not touched here.
    """
    base = f"{title}\n\n{body}"
    if valid_from is None and valid_to is None:
        return hashlib.sha256(base.encode()).hexdigest()
    vf = valid_from.astimezone(UTC).isoformat() if valid_from else ""
    vt = valid_to.astimezone(UTC).isoformat() if valid_to else ""
    base_digest = hashlib.sha256(base.encode()).hexdigest()
    return hashlib.sha256(f"{base_digest}\nvalid:{vf}..{vt}".encode()).hexdigest()


def ingest(
    project: str,
    type: str,
    title: str,
    body: str,
    *,
    kind: str = "manual",
    uri: str = "",
    trust: str = "verified",
    tags: list[str] | None = None,
    meta: dict[str, Any] | None = None,
    code_ref: CodeRef | dict | None = None,
    raw_ref: dict | None = None,
    raw_content: bytes | None = None,
    is_source: bool = False,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
) -> int | None:
    """Ingest one item. Returns the new item id, or None if a content-hash duplicate."""
    with transaction() as conn:
        return ingest_in(
            conn,
            project,
            type,
            title,
            body,
            kind=kind,
            uri=uri,
            trust=trust,
            tags=tags,
            meta=meta,
            code_ref=code_ref,
            raw_ref=raw_ref,
            raw_content=raw_content,
            is_source=is_source,
            valid_from=valid_from,
            valid_to=valid_to,
        )


def _validated_raw_ref(conn: psycopg.Connection, ref: dict) -> dict:
    """Check a raw-region anchor against the archive it claims to point into.

    An unverifiable anchor is worse than none — it carries the authority of
    provenance without the substance. So the source must exist, be readable by
    this caller, actually hold raw content, and the byte range must lie inside
    it. Anything else is refused at ingest rather than discovered later by
    whoever tries to follow the citation.
    """
    from kbcore import documents

    if not isinstance(ref, dict):
        raise InvalidOperation("raw_ref must be an object")
    try:
        source_id = int(ref["source_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidOperation("raw_ref.source_id is required and must be an integer") from exc
    start = int(ref.get("start", 0) or 0)
    end = ref.get("end")
    end = int(end) if end is not None else None
    if start < 0 or (end is not None and end <= start):
        raise InvalidOperation("raw_ref range must satisfy 0 <= start < end")

    info = documents.describe_raw(source_id)  # raises NotFound / applies read scope
    size = int(info["bytes"])
    if start >= size or (end is not None and end > size):
        raise InvalidOperation(
            f"raw_ref range {start}..{end} lies outside the {size}-byte source {source_id}"
        )
    out = {"source_id": source_id, "start": start, "bytes": size, "uri": info["uri"]}
    if end is not None:
        out["end"] = end
    # Line numbers are a convenience for humans, but an unchecked one is a claim
    # the citation cannot support — validate against the source's real line count.
    lines = int(info.get("lines") or 0)
    for key in ("line_start", "line_end"):
        if ref.get(key) is None:
            continue
        try:
            n = int(ref[key])
        except (TypeError, ValueError) as exc:
            raise InvalidOperation(f"raw_ref.{key} must be an integer") from exc
        if n < 1 or (lines and n > lines):
            raise InvalidOperation(f"raw_ref.{key}={n} is outside the source's {lines} line(s)")
        out[key] = n
    if ref.get("line_end") is not None and ref.get("line_start") is not None:
        if int(ref["line_end"]) < int(ref["line_start"]):
            raise InvalidOperation("raw_ref.line_end precedes line_start")
    if ref.get("note") is not None:
        out["note"] = str(ref["note"])[:500]
    return out


def ingest_in(
    conn: psycopg.Connection,
    project: str,
    type: str,
    title: str,
    body: str,
    *,
    kind: str = "manual",
    uri: str = "",
    trust: str = "verified",
    status: str = "active",
    tags: list[str] | None = None,
    meta: dict[str, Any] | None = None,
    code_ref: CodeRef | dict | None = None,
    raw_ref: dict | None = None,
    raw_content: bytes | None = None,
    is_source: bool = False,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
) -> int | None:
    """Ingest within the caller's transaction (composition point for supersede).

    valid_from/valid_to are the optional VALID-TIME interval (WP1): when the fact
    was true in the world, orthogonal to created_at (when the KB learned it). Both
    default NULL (unbounded / still true). Naive datetimes are coerced to UTC so
    the TIMESTAMPTZ columns stay tz-aware (Invariant 7).

    ``status`` is the item's initial lifecycle state (default 'active'; owner/CLI/
    worker never pass anything else). The quarantine value 'pending' is the
    mechanism kbcore.web_write.save_for_review uses to hold a non-owner web save
    out of retrieval until the owner promotes it (A11-3 finding 6) — validated here
    against ITEM_STATUSES so no surface can insert an off-CHECK status.
    """
    valid_from = _as_utc(valid_from)
    valid_to = _as_utc(valid_to)
    if valid_from is not None and valid_to is not None and valid_from >= valid_to:
        # Half-open interval [valid_from, valid_to): from == to is empty and
        # from > to is inverted — both match NO as_of instant, so reject at the
        # single write point instead of silently storing an unqueryable fact.
        raise InvalidOperation(
            f"valid_from ({valid_from.isoformat()}) must be strictly before "
            f"valid_to ({valid_to.isoformat()})"
        )
    if type not in ITEM_TYPES:
        raise ValueError(f"unknown item type {type!r}")
    if kind not in SOURCE_KINDS:
        raise ValueError(f"unknown source kind {kind!r}")
    if status not in ITEM_STATUSES:
        raise ValueError(f"unknown item status {status!r}")
    # Tiered access (PLAN.md §10): the SAVE capability gates the write FEATURE; the
    # rw grant below gates the ROWS — the walls AND. Per-principal-constant, so
    # zero target-existence signal; a no-op for owner/CLI/worker (implicit OWNER)
    # and for backfilled rw-grantees (contributors, migration 012) — a future
    # reader/guest is now double-gated.
    scope.require_cap(scope.CAP_SAVE)
    # Public-only instance: reject writes to non-public (or new, default-private)
    # projects. No-op on a full-access instance. Covers ingest/kb_save/summary/etc.
    scope.assert_writable(project)

    # FIX 1 (A11-3 findings 4/5/8/10/11/21) — the TRUST CHOKEPOINT (Invariant 2).
    # A non-owner principal must NEVER cause sources.trust='verified': coerce here,
    # immediately AFTER the require_cap/assert_writable gate and BEFORE the sources
    # INSERT, regardless of the caller-passed value. This single kbcore point closes
    # /save, the supersede new_body path (supersede -> ingest_in), and MCP
    # kb_save/kb_supersede for rw token grantees. Owner keeps its explicit trust;
    # CLI/worker run as implicit OWNER (scope non-server mode -> OWNER), unaffected.
    if not scope.current().is_owner:
        trust = "unverified"

    body = normalize(body)
    title = normalize_title(title)
    body, redactions = scrub(body)
    title, title_redactions = scrub(title)
    merge_redactions(redactions, title_redactions)
    # FIX 2 (A11-3 finding 24) — extend the secret scrubber past title/body to the
    # uri, every tag, and every code_ref/meta string leaf, at this same kbcore
    # chokepoint (Invariant 2). Previously a token in a tag/uri/code_ref stored (and
    # rendered) unredacted. uri is part of UNIQUE(kind,uri,content_hash), so scrub it
    # BEFORE the hash/INSERT; scrub is deterministic so idempotency/dedupe hold.
    uri = scrub_tree(uri, redactions)  # type: ignore[assignment]
    if tags:
        # One line each, like the title: results are read line by line, so a line break in a
        # tag could start one that looks like another result. CodeRef does the same itself.
        clean = scrub_tree(list(tags), redactions)
        tags = [t for t in map(normalize_title, clean) if t]  # type: ignore[arg-type]
    if code_ref is not None:
        ref = code_ref if isinstance(code_ref, CodeRef) else CodeRef(**code_ref)
        code_ref = CodeRef(**scrub_tree(ref.model_dump(), redactions))  # type: ignore[arg-type]
    if meta:
        meta = scrub_tree(meta, redactions)  # type: ignore[assignment]
    chash = content_hash(title, body, valid_from, valid_to)

    conn.execute("INSERT INTO projects (name) VALUES (%s) ON CONFLICT DO NOTHING", (project,))

    row = conn.execute(
        """
        INSERT INTO sources (kind, uri, project, content_hash, trust)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (kind, uri, content_hash) DO NOTHING
        RETURNING id
        """,
        (kind, uri, project, chash, trust),
    ).fetchone()
    if row is None:
        return None  # DATA-1: same content re-ingested is a no-op
    source_id = row[0]

    if raw_content is not None and kind in ("file", "session", "git"):
        raw_path = archive_original(project, raw_content, redactions)
        conn.execute("UPDATE sources SET raw_path = %s WHERE id = %s", (raw_path, source_id))

    full_meta = dict(meta or {})
    if redactions:
        full_meta["redactions"] = redactions
    if code_ref is not None:
        ref = code_ref if isinstance(code_ref, CodeRef) else CodeRef(**code_ref)
        full_meta["code_ref"] = ref.model_dump(exclude_none=True)
    if raw_ref is not None:
        # A raw_ref says "this claim came from bytes X..Y of that archived
        # source". Validated HERE, at the chokepoint, because an anchor that
        # points at nothing is worse than no anchor: it reads as provenance
        # while being unverifiable. The referenced source must exist, belong to
        # a project this caller may read, actually have raw content, and the
        # range must fall inside it.
        # Scrubbed like every other meta leaf. This was assigned AFTER the meta
        # scrub above, making raw_ref the one leaf a secret could ride through
        # (its free-text `note` is caller-supplied) — the hole A11-3 FIX 2 closed.
        full_meta["raw_ref"] = scrub_tree(_validated_raw_ref(conn, raw_ref), redactions)

    item_id = conn.execute(
        """
        INSERT INTO items (source_id, project, type, title, body, tags, meta,
                           status, valid_from, valid_to)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            source_id,
            project,
            type,
            title,
            body,
            tags or [],
            Jsonb(full_meta),
            status,
            valid_from,
            valid_to,
        ),
    ).fetchone()[0]

    # The source splitter is only for actual raw source files (inbox drops,
    # Phase 3); a markdown-bodied snippet must keep §5.2 fence atomicity, so
    # routing is by the caller's is_source flag, never by item type.
    chunks = chunk_mod.chunk_text(title, body, is_source=is_source)
    if chunks:
        _insert_chunks(conn, item_id, chunks)

    # Derive entities from the (verbatim) tags + code_ref — GPU-free, so it runs
    # synchronously in-transaction without touching the 14B extractor (Phase 5,
    # Invariant 8). Same connection ⇒ commits atomically with the item.
    entities_mod.extract_entities_in(conn, item_id, project, tags or [], code_ref)
    scope.log_write(conn, item_id, "ingest")  # audit: attribute grantee writes
    return item_id


def find_duplicate(
    title: str,
    body: str,
    *,
    kind: str = "chat",
    uri: str = "",
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
) -> int | None:
    """Item id whose source matches this content's dedupe key, or None.

    Lets callers (MCP kb_save) point at the existing item when ingest reports
    a duplicate, instead of a dead-end 'nothing ingested'. The valid-time interval
    must match too (it is part of the hash — WP1), so a same-text/different-interval
    save is correctly seen as NOT a duplicate.
    """
    from kbcore import scope
    from kbcore.db import connect

    title_n, _ = scrub(normalize_title(title))
    body_n, _ = scrub(normalize(body))
    # uri is scrubbed at ingest before the sources INSERT (FIX 2), so the dedupe
    # lookup must scrub it identically or a secret-bearing uri would never match.
    uri, _ = scrub(uri)
    chash = content_hash(title_n, body_n, _as_utc(valid_from), _as_utc(valid_to))
    # Never hand back the id of an item the caller cannot read — kb_save's dup path
    # would otherwise turn a content match into an id/existence oracle for a
    # withheld item (review finding). A withheld dup → return None (public-only
    # AND/OR grantee scope). NOTE: the sources UNIQUE(kind,uri,content_hash) is
    # global, so a *new* save of content byte-identical to a withheld item still
    # dedupes away and reports "duplicate content — nothing ingested"; that
    # residual content-hash existence oracle is a known, accepted residual (it
    # requires already possessing the exact bytes) — see the final risk notes.
    gate, gate_params = scope.project_predicate("i.project")
    gate_sql = f"AND {gate}" if gate else ""
    with connect() as conn:
        row = conn.execute(
            f"""
            SELECT i.id FROM items i
            JOIN sources s ON s.id = i.source_id
            WHERE s.kind = %s AND s.uri = %s AND s.content_hash = %s {gate_sql}
            ORDER BY i.id LIMIT 1
            """,  # noqa: S608 — gate is a constant fragment; values ride params
            (kind, uri, chash, *gate_params),
        ).fetchone()
    return row[0] if row else None


def _insert_chunks(conn: psycopg.Connection, item_id: int, chunks: list[str]) -> None:
    """Embed and insert chunks, reusing embeddings for identical text (DATA-1)."""
    hashes = [hashlib.sha256(c.encode()).hexdigest() for c in chunks]
    known: dict[str, str] = {}
    rows = conn.execute(
        """
        SELECT DISTINCT ON (text_hash) text_hash, embedding::text FROM chunks
        WHERE text_hash = ANY(%s) AND embed_model = %s AND embedding IS NOT NULL
        """,
        (hashes, settings.kb_embed_model),
    ).fetchall()
    known = {h: e for h, e in rows}

    # Dedupe by hash before embedding: identical chunk texts embed once.
    missing: dict[str, str] = {}
    for c, h in zip(chunks, hashes, strict=True):
        if h not in known and h not in missing:
            missing[h] = c
    if missing:
        vectors = embed_mod.embed_texts(list(missing.values()))
        for h, vec in zip(missing.keys(), vectors, strict=True):
            known[h] = json.dumps(vec, separators=(",", ":"))

    conn.cursor().executemany(
        """
        INSERT INTO chunks (item_id, ord, text, text_hash, embedding, embed_model)
        VALUES (%s, %s, %s, %s, %s::vector, %s)
        """,
        [
            (item_id, ord_, text, h, known[h], settings.kb_embed_model)
            for ord_, (text, h) in enumerate(zip(chunks, hashes, strict=True))
        ],
    )


def archive_original(project: str, raw: bytes, redactions: dict[str, int] | None = None) -> str:
    """Archive an original behind the filter that its text gets, and return the path.

    kb_read_raw hands whole blobs back, so what scrub() keeps out of an item must not lie here
    in clear. What is no text (PDF, DOCX, an image) is stored byte for byte: the rules would
    find nothing in it and could damage it. The blob is named by the ORIGINAL's hash, so two
    documents that scrub alike cannot overwrite each other. What was removed is counted into
    ``redactions``.
    """
    text = _original_text(raw)
    if text is None:
        return archive_raw(project, raw)
    clean, found = scrub(text[0])
    if redactions is not None:
        merge_redactions(redactions, found)
    return archive_raw(project, clean.encode(text[1], errors="surrogateescape"), key=raw)


def _original_text(raw: bytes) -> tuple[str, str] | None:
    """A file's text and the codec that turns it back into the same bytes; None if it is no text.

    What is not UTF-8 is still text when it holds no NUL byte (one CP1252 character is enough
    for that): surrogateescape carries such bytes through. PowerShell writes UTF-16 with a mark.
    A PDF can lack NUL bytes too, when its pages are packed as ASCII85, and a rule that hits in
    there leaves a file that no reader opens. So it is known by its first bytes.
    """
    if raw[:64].lstrip(b"\xef\xbb\xbf\r\n\t ").startswith((b"%PDF-", b"%!PS")):
        return None
    marked = {b"\xff\xfe": "utf-16-le", b"\xfe\xff": "utf-16-be"}.get(raw[:2])
    for codec in (marked, "utf-8"):
        try:
            if codec:
                return raw.decode(codec), codec
        except UnicodeDecodeError:
            continue
    return None if b"\x00" in raw else (raw.decode("utf-8", errors="surrogateescape"), "utf-8")


def archive_raw(project: str, raw: bytes, *, key: bytes | None = None) -> str:
    """Store bytes zstd-compressed under KB_RAW (OPS-4), exactly as given. Idempotent: a file
    that exists is never rewritten. Callers use :func:`archive_original`, which scrubs first.
    ``key`` is what the file is named by (its hash), ``raw`` itself by default.
    """
    directory = settings.raw / project
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{hashlib.sha256(key if key is not None else raw).hexdigest()[:16]}.zst"
    if not path.exists():
        path.write_bytes(zstandard.ZstdCompressor(level=9).compress(raw))
    return str(path)
