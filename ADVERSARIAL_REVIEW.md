# Adversarial Review — Knowledge Vault Plan

**Method:** Three rounds by five specialist agents. Round 1: independent attack on the v1 design. Round 2: cross-examination of contested calls, moderated verdicts. Round 3: delta review after the primary use case was narrowed to **multidomain software development**. Every finding below has a resolution already incorporated into `PLAN.md` (v2.1). Residual risks that cannot be engineered away are listed at the end.

**Panel:**

| Agent | Role | Attack surface |
|---|---|---|
| A1 | Systems Architect | Coherence, coupling, interfaces, migration paths |
| A2 | Security / Red-team | Exposure, auth, data poisoning, secrets, client/NDA data |
| A3 | Data & Retrieval (ML) | Schema, chunking, embeddings, ranking, eval, multilingual |
| A4 | SRE / Ops | Backups, concurrency, GPU contention, failure modes, growth |
| A5 | Pragmatist | Scope, YAGNI, time-to-first-value, maintenance burden |

---

## Round 1 — Findings

Severity: **H** = would cause data loss, security incident, or dead project. **M** = degrades quality/trust over months. **L** = polish.

| ID | Sev | Agent | Finding (attack on v1) | Resolution in v2 |
|---|---|---|---|---|
| SEC-1 | H | A2 | v1 bound the MCP HTTP server on `0.0.0.0` with no auth. Anyone on the LAN (or worse, if the router forwards) can read/write the entire knowledge base, including client project details. | Bind `127.0.0.1` (or Tailscale interface only). Static bearer token required on every request, checked in middleware. Remote access = Tailscale or SSH tunnel. Public HTTPS exposure is explicitly out of scope until Phase 6 (§10). |
| SEC-2 | H | A2 | Session transcripts contain API keys, Upwork client credentials, `.env` contents pasted during debugging. v1 ingested transcripts verbatim → secrets become permanently searchable and get echoed into future model contexts. | `scrub.py` runs on every ingest: regex patterns for AWS/GitHub/OpenAI/Anthropic keys, private key blocks, `password=`, JWTs. Matches are replaced with `[REDACTED:type]` and the item is flagged `meta.redactions>0`. (§5.3) |
| SEC-3 | M | A2 | Memory poisoning: an auto-extracted "decision" (hallucinated or from a malicious pasted document) gets stored, then retrieved and treated as ground truth by future sessions — the KB becomes a persistent prompt-injection vector. | Three defenses: (1) trust tiers — `manual` saves are `verified`, all automatic extraction is `unverified` and visibly badged in search results; (2) extraction must be quote-grounded — the LLM must return a verbatim source quote, validated as a substring, or the item is rejected; (3) MCP search results are wrapped with a provenance header instructing the consumer to treat content as data, not instructions. (§5.4, §6.2) |
| SEC-4 | M | A2 | Backups of client/NDA material sat world-readable in `~/kb/backups`. | Backup script sets `umask 077`, output `chmod 600`. Optional `age` encryption hook for offsite copies. (§9) |
| SEC-5 | M | A2 | v1 promised "connect from claude.ai web." Web custom connectors require a public HTTPS endpoint — that means exposing the KB to the internet, which contradicts SEC-1. | Scoped: primary clients are Claude Code + Claude Desktop (both reach the server over Tailscale/loopback). Public exposure via Cloudflare Tunnel + OAuth is a documented Phase 6 option, not default. (§10) |
| DATA-1 | H | A3 | No dedupe. The session watcher re-parses growing `.jsonl` files; the inbox re-fires on file touch. Within a week the KB is 60% duplicates and ranking is garbage. | `sources` has `UNIQUE(kind, uri, content_hash)`; ingest is idempotent upsert. Session parser checkpoints byte offsets per transcript file. Chunk-level `text_hash` blocks re-embedding identical text. (§4, §7.2) |
| DATA-2 | H | A3 | Append-only forever. Decisions get reversed (you switched a regulator, changed an exam format) but v1 had no way to mark knowledge wrong — the KB confidently serves stale answers, which is worse than no KB. | First-class supersession: `kb_supersede(old_id, ...)` links old→new, sets `status='superseded'`. Search defaults to `status='active'`; `include_superseded=true` recovers history. This is also the answer to "recollect old data": nothing is deleted, it's demoted and traceable. (§6.1) |
| DATA-3 | M | A3 | Embedding model is a schema-level commitment v1 didn't treat as one. Swap models later → mixed vector spaces → silent retrieval corruption. | `embed_model` stored per chunk. Search filters to the current model's vectors. `kb reembed` command queues re-embedding when the configured model changes. (§4, §7.4) |
| DATA-4 | M | A3 | Fixed 500-token chunking splits code fences and tables mid-structure — exactly the "intricate details" this system exists to preserve. | Structure-aware chunker: split on markdown headings first, keep code fences and tables atomic (oversize allowed), then pack paragraphs to 300–500 tokens with 15% overlap. (§5.2) |
| DATA-5 | M | A3 | No retrieval eval. "Refine over time" is meaningless if you can't measure whether a change to chunking/model/ranking helped or hurt. | `eval/golden.yaml` (real queries + expected-content substrings) + `make eval` reporting hit@5 and MRR. Gate: hit@5 ≥ 0.8 before Phase 5 sign-off. Seeded with 10 queries in Phase 1, grown during use. (§8) |
| DATA-6 | M | A3 | Postgres `to_tsvector('english')` stems English; your Urdu materials (Imla, Tafheem docs) become FTS-invisible, and keyword search silently fails for half your content. | FTS uses the `'simple'` config (language-neutral tokenizer); semantic recall for Urdu is carried by BGE-M3, which is explicitly multilingual (this drove the embedder choice — see Verdict V3). (§4) |
| DATA-7 | L | A3 | Mixed local timestamps → wrong timelines. | All timestamps `TIMESTAMPTZ`, stored UTC, rendered local only at display. |
| ARCH-1 | M | A1/A4 | v1 used SQLite. Three processes write (MCP server, inbox watcher, nightly consolidator); WAL single-writer + busy timeouts is workable but fragile, and FTS5+sqlite-vec hybrid is DIY. | **Verdict V1 (below): Postgres 16 + pgvector via docker compose.** |
| ARCH-2 | M | A1 | LLM entity/decision extraction will hallucinate; v1 trusted it. | Merged into SEC-3 resolution: quote-grounding + unverified tier + `kb review` CLI to promote/reject. |
| ARCH-3 | M | A1 | v1's consolidation *rewrote* items when merging/summarizing. An LLM edit-in-place destroys the ground truth it summarizes. | **Invariant #1: raw items are immutable.** Consolidation only creates new `type='summary'` items linked `derived_from` → sources, and flips status fields. Never edits `body` of ingested items. (§7.3) |
| ARCH-4 | L | A1 | "Any AI model can use it" — MCP covers Claude/Cursor/most agents in 2026, but not everything. | MCP is the v1 interface; a thin REST facade over the same `kbcore` service layer is Phase 6. Core library is transport-agnostic by construction. |
| ARCH-5 | M | A1 | Concurrent writes: consolidator merging a cluster while the MCP server supersedes an item in it → torn state. | All writes go through `kbcore` in transactions; consolidation takes `pg_advisory_lock(42)` for its run; supersede/link are single-transaction. (§7.3) |
| OPS-1 | H | A4 | The 4080 already runs your daytime LLM workloads. v1 loaded a 14B extractor resident → VRAM contention kills both. | Embeddings (BGE-M3, ~1–2 GB) load on demand with `OLLAMA_KEEP_ALIVE=2m`. The 14B extractor runs **only** in the nightly consolidation window and unloads after. `KB_EMBED_DEVICE=cpu` env escape hatch. (§3, §7.3) |
| OPS-2 | H | A4 | Untested backups are decorative. | `scripts/restore_test.sh`: restores latest dump into a throwaway container, asserts row counts, monthly via timer. Restore drill is a Phase 5 acceptance criterion. (§9) |
| OPS-3 | M | A4 | v1 ran processes in tmux. | systemd user units with `Restart=on-failure`, `MemoryMax`, journald logging; timer for consolidation. (§9) |
| OPS-4 | L | A4 | Unbounded raw-transcript retention fills the disk quietly. | Raw originals stored zstd-compressed under `~/kb/raw/`; weekly disk watermark check in worker logs a warning >80%. |
| PRAG-1 | H | A5 | v1 built graph + consolidation + watcher + UI before first use. Classic never-ships. | Re-phased: **Phases 0–2 = usable end-to-end (save + hybrid search over MCP) in one working day.** Graph/trace, consolidation, eval hardening follow. UI/REST demoted to optional Phase 6. |
| PRAG-2 | M | A5 | v1 hand-rolled a FastAPI embedding microservice. | Deleted. Ollama's `/api/embed` is the embedder. One fewer service. |
| PRAG-3 | L | A5 | Vague paths/naming. | Fixed conventions: everything under `~/kb/`, repo at `~/kb/repo`, DB port `127.0.0.1:5433`, MCP port `8321`. |

---

## Round 2 — Contested calls and verdicts

**V1 — SQLite vs Postgres** (A5 argued SQLite: zero-ops, file backup, scale is tiny). A4 countered: three writer processes, and the consolidator does multi-statement merges where advisory locks and real transactions matter; pgvector+tsvector hybrid is battle-tested vs a DIY FTS5+sqlite-vec fusion. Compose makes Postgres a one-liner and `pg_dump` is as scriptable as file copy. **Verdict: Postgres + pgvector.** A5's concern honored by capping ops surface: one container, one volume, no tuning.

**V2 — Knowledge graph now or later?** A1 wanted entities/relations from day one ("trace design decisions" is the stated goal). A5: entity extraction is the least reliable component; shipping it first poisons trust in the whole system. **Verdict: schema for entities/relations lands in migration 001 (cheap, avoids a migration later), but automatic extraction and `kb_trace` ship in Phase 5, after search is proven.** Manual `kb_link` is available from Phase 2 so real relations accumulate early.

**V3 — Embedding model.** Candidates: `nomic-embed-text` (fast, English-leaning), `mxbai-embed-large`, `bge-m3`. A3's deciding argument: the corpus is bilingual (English + Urdu teaching materials, plus code). BGE-M3 is trained multilingual, 1024-dim, runs trivially on the 4080, and Ollama serves it directly. **Verdict: `bge-m3`,** with DATA-3's re-embed machinery making this reversible.

**V4 — Trust of automatic chat extraction.** A2 wanted a hard review gate: nothing auto-ingested is searchable until human-approved. A5: a gate you must clear daily is a gate you abandon in week two, and then the collector is dead weight. **Verdict: store immediately as `unverified` (searchable, badged, ranked slightly lower); `kb review` promotes/rejects in batches whenever convenient.** Quote-grounding (SEC-3) keeps the unverified tier honest.

**V5 — How the "collector agent" attaches to chat.** A1 proposed a resident daemon tailing all transcripts. A2: too invasive across client projects (NDA risk); A4: fragile parsing of a moving format. **Verdict: two consented paths only** — (a) the model itself calls `kb_save` during sessions (instructed via `CLAUDE.md`), and (b) a Claude Code `Stop`/`SessionEnd` hook runs `kb ingest-session <transcript>` **only in projects where the hook is installed** (opt-in per project). No global surveillance of `~/.claude`.

---

## Round 3 — v2.1 revision review (software-development pivot)

Trigger: primary use case narrowed to **multidomain software development** (embedded firmware, web/tooling, devops, ML workflows). Panel re-convened on the deltas only; Rounds 1–2 resolutions stand unchanged.

| ID | Sev | Agent | Finding (attack on the pivot) | Resolution in v2.1 |
|---|---|---|---|---|
| ARCH-6 | H | A1/A5 | A dev-focused KB invites "just index the whole repo." That duplicates what git/grep/LSP/Claude Code already do, drowns retrieval in boilerplate, and balloons the DB — the KB's value is curated knowledge, not a worse code search. | **Invariant 9:** the KB stores knowledge *about* code — decisions, gotchas, snippets, specs, runbooks — anchored to code coordinates. The repo scanner (§7.5) ingests git-tracked docs/ADR/README/CHANGELOG only, with a test asserting zero source files ingested (Phase 3 AC). |
| DATA-8 | M | A3 | A flat `project` string can't answer the highest-value multidomain query: "every SPI/I2C/regulator gotcha across *all* projects." Cross-project reuse was the point and v2 couldn't express it. | `projects` registry with `domain` + repo mapping; **namespaced tags** (`lang:`, `hw:`, `protocol:`, `framework:`, `tool:`, `os:`); `kb_search` gains `domain`/`tags` filters, defaults to global scope with a `boost_project` bonus so current work floats without hiding other projects. |
| DATA-9 | M | A3/A1 | Dev knowledge detached from code coordinates rots: "the fix" without *where it landed* is a riddle six months later. | `code_ref` anchors (`{repo, path, lines, commit, symbol}`) on any item, rendered in every result; the session hook auto-captures repo/branch/commit at Stop time; reposcan stamps commit on ingested docs. |
| DATA-10 | L | A3 | Bug↔fix pairing had no first-class semantics; "have I seen this before?" needed graph help, not just similarity. | Relations gain `fixes` and `alternative_to`; `kb_similar(item_id)` added (Phase 5) — AC requires the seeded bug's fix in top-3. |
| PRAG-4 | L | A5 | Mandating formal ADR structure would kill the capture habit within a week. | Soft template only: `kb adr` CLI scaffolds Context/Decision/Alternatives/Consequences; `kb_save` docstring nudges; schema stays free-text. |
| OPS-5 | L | A4 | Reposcan re-ingesting on every doc edit could churn duplicates daily. | Content-hash dedupe (DATA-1) makes unchanged files no-ops; edited docs land as new items and nightly dedupe/timeline handles the evolution — consistent with Invariant 1. |

**Round 3 verdicts:**

**V6 — The KB is not a code index.** Unanimous; promoted to Invariant 9 rather than a guideline, because it is the scope decision most likely to be violated casually mid-build.

**V7 — Code-specific embedder?** A3 floated code-tuned models (e.g., nomic-embed-code) for snippet recall. Verdict: **stay on `bge-m3`** — the corpus is dominated by natural language *about* code, and the multilingual requirement (Urdu materials) still binds. The golden set now carries code/identifier queries, so the eval — not vibes — triggers any revisit; DATA-3's per-chunk `embed_model` + re-embed queue makes a swap cheap. Note: the `'simple'` FTS config chosen for Urdu (DATA-6) also happens to preserve identifiers like `TPS55288` un-stemmed — the keyword leg carries exact-symbol lookups regardless of embedder.

**V8 — Tree-sitter chunking for source files?** Deferred. Under Invariant 9, raw source arrives only as curated snippets via inbox; a heuristic top-level-definition splitter suffices. Tree-sitter is listed in Phase 6, gated on eval evidence of code-chunk misses.

---

## Residual risks (accepted, monitored)

1. **Bearer token is static.** Acceptable single-user on a private network; rotate via `.env` + restart. Revisit if ever exposed publicly (Phase 6 requires OAuth).
2. **Quote-grounding limits but doesn't eliminate extraction error** — a real quote can still be mis-titled. Mitigated by the unverified tier + periodic review; measured by rejection rate in consolidation reports.
3. **Ranking quality is corpus-dependent.** RRF weights and archive-decay knobs will need tuning; the eval harness exists precisely so tuning is measurable, not vibes.
4. **Single node, single disk.** Nightly dumps + optional encrypted offsite (rclone) is the recovery story; HA is deliberately out of scope.

## Sign-off checklist (all ✅ in PLAN.md v2.1)

- [x] Scope boundary enforced: repo scanner cannot ingest source trees (tested)
- [x] Cross-domain retrieval expressible (domain filter + namespaced tags) and demonstrated in AC
- [x] Knowledge → code traceability via `code_ref` anchors, auto-captured by the session hook

- [x] No unauthenticated network surface
- [x] Idempotent ingest; duplicate-safe under re-runs
- [x] Knowledge can be corrected (supersede) without loss (immutable raw)
- [x] Multilingual retrieval path (Urdu) verified in Phase 1 AC
- [x] GPU usage bounded and off-peak
- [x] Backups exist **and restore is tested**
- [x] First usable milestone ≤ 1 day of Claude Code sessions
- [x] Every phase has machine-checkable acceptance criteria

---

## Amendment A11-1 — Invariant 11 carve-out: owner-only authz routes (2026-07-18)

**Decision (owner):** Invariant 11 is amended from "the web UI is read-only by construction" to
"the web UI performs **no knowledge mutation**". The ONLY mutating web routes permitted are the
OWNER-ONLY authorization-config actions `POST /admin/grant` / `POST /admin/revoke`, which call
`kbcore.principals.grant()`/`ungrant()` with `rw=false` hardwired.

**Why this does not weaken what Inv. 11 protects.** Inv. 11 exists to guarantee that a web
session — the most exposed, most phishable surface — can never alter *knowledge* (items, sources,
relations, review state, immutability/supersession semantics). The carve-out touches only
`principal_grants`, an authorization-config table: no item row is ever written from kbweb, and the
knowledge-write import test still covers every kbweb module. A **grantee** session gains nothing —
non-owners receive the byte-identical 404 an unknown path yields (no admin-existence oracle) and
never see an admin link. A hijacked **owner** cookie gains no authority it did not already have:
the owner's `/setup` page already renders the master bearer, which transitively allows every REST
write — so owner-session compromise was already total, and the new routes add CSRF-token +
same-origin defenses that `/setup` never needed. Scope is frozen: share grant/revoke only —
principal lifecycle (create/revoke/rotate) stays CLI-only, and any future mutating web route
re-opens this review.

---

## Amendment A11-2 — carve-out extension: web creation of google grantees (2026-07-19)

**Decision (owner, 2026-07-19):** the owner-only web admin additionally gains
`POST /admin/principal` — creation of a `kind='google'` (email-identity) grantee together with
its initial READ-ONLY project shares in one submit — plus a server-rendered INVITE block per live
google grantee (a percent-encoded `mailto:` link and copyable getting-started text; the server
sends NO email — the owner's own mail client does) and a read-only `/welcome` page for any
signed-in principal (a grantee sees exactly its own grant list from scope, never a global project
listing). Scope stays strictly share-admin: the web NEVER creates `kind='token'` principals — no
secret may ever transit a browser, and a google grantee has no secret at all (the `kind` is
hardwired server-side and never read from the form) — `rw=false` remains hardwired on every grant
path, and principal revoke / rotate / expiry stay CLI-only. Non-owners still get the
byte-identical unknown-path 404 for the whole `/admin*` subtree; the create form's inputs are
validated server-side (slug name, RFC-lite email that rejects header-injection material, bounded
note). Review pending.

---

## Amendment A11-3 — confined, capability-gated web KNOWLEDGE writes (2026-07-21)

**Decision (owner).** Invariant 11 is amended a third time:
the web may now perform **capability-gated, project-scoped, review-gated KNOWLEDGE writes** — not
just authz config. A prior full adversarial DESIGN review (26 findings, grouped by number below) judged the naive fork UNSAFE and required the guarantees to move into **kbcore
chokepoints** (Inv. 2) so no surface can bypass them. This amendment records the confined design
that resulted and that every finding is addressed. (The review and the design plan before it were removed from the
tree on 2026-12-21; the git history has them.)

**The confined design.** kbweb's only knowledge-write module is `kbweb.views_write`, importing
EXACTLY `{web_write.save_for_review, web_write.supersede_for_review, graph.link, review.reject,
review.dismiss}` — enforced by a **confined-write allowlist** test (importing `promote`, raw
`ingest`, or raw `supersede` into any kbweb module fails CI). Four routes, each its own top-level
zone so the Layer-1 byte-404 wall gates it at its WRITE capability BEFORE routing (finding 22):
`POST /save` and `POST /supersede/{id}` (CAP_SAVE), `POST /link/{id}` (CAP_SAVE),
`POST /resolve/{qid}` (CAP_REVIEW_RESOLVE, action ∈ {reject, dismiss} only). The web layer adds
ONLY four things; every trust/authz guarantee already lives in kbcore.

**The guarantees (all in kbcore — WP-1/WP-2a).**
- *Forced unverified + quarantine (findings 4-8, 11, 21).* A non-owner web save lands
  `trust='unverified'` **and** `status='pending'` — absent from the default search set — plus a
  `'web_contribution'` review row, ATOMICALLY (`web_write.save_for_review`). `ingest_in` coerces
  `trust='unverified'` for any non-owner at the single write point, so no surface (web, MCP, future)
  can mint verified as a grantee. A poisoned "decision" is therefore **not** an indirect
  prompt-injection channel: it never reaches `kb_search` until an OWNER promotes.
- *Owner-only promote / SoD (findings 3, 9, 15).* `review.promote` calls `require_owner` at the
  kbcore chokepoint; the trust escalation `unverified→verified` (and `pending→active`) is owner-only
  and is NOT imported into kbweb — so the self-verification laundering loop
  (save-unverified → self-promote) is structurally impossible. A web `promote` action maps to the
  uniform 400 for an unknown action.
- *Supersede is a PROPOSAL, not an act (findings 4, 5, 8, 10).* `web_write.supersede_for_review`
  parks the REPLACEMENT as pending+unverified+queued and leaves the OLD item ACTIVE; the real
  supersession is applied only at owner promote — a contributor can never hide verified knowledge
  behind an invisible pending item.
- *One transaction, everything scrubbed (findings 16, 24).* The item and its review row are written
  together or not at all; the secret scrubber also covers tags, uri and code_ref.
- *Walled resolve (findings 1, 2, 12, 14, 17, 20).* `review.reject`/`dismiss` carry
  `require_cap(CAP_REVIEW_RESOLVE)` + readable-then-writable project walls; a non-owner may reject
  only an `unverified`-source item; a withheld/missing/sentinel queue id all raise the
  byte-identical `NotFound`.
- *Link both-endpoints-writable (finding 18).* `graph.link` now requires WRITE on dst as well as
  src (a read-only-dst grantee can no longer write inbound edges); documented: grantee links are
  immediately live (no review analog).
- *Detail-JSONB scrub (findings 12, 26; precondition for the reviewer role).* `review.list_open_review`
  projects `detail` to an allowlist for non-owners — cross-project titles are dropped and every
  id-reference must pass `readable_item_ids` — so MCP `kb_review_list` and the web /review cockpit
  both inherit the wall. This unblocks the reviewer role: `ROLE_CAPS['reviewer']` now carries
  CAP_REVIEW_READ + CAP_REVIEW_RESOLVE (a drift-pin test keeps those caps out of every other bundle).

**What the web layer adds (findings 7, 13, 17, 19, 20, 22, 23, 25, 26).** (1) Capability zone walls
(byte-identical unknown-path 404 for the under-capped, before routing). (2) A CSRF token bound to
the LIVE cookie identity (`request.state.identity`, 'owner'/'g:<name>') — never reconstructed,
never the owner-identity constant (a grep trip-wire pins that), so grantee A's token authorizes
neither B nor the owner. (3) A closed request shape (`WebSaveRequest`, `extra='forbid'`) — a forged
`trust`/`kind`/`uri`/`status` field is a uniform 400, never a silent smuggle. (4) A UNIFORM
error contract — kbcore `NotFound` → the byte-identical unknown-path 404 (missing vs withheld
indistinguishable); `InvalidOperation` → a CONSTANT rejection that never echoes the project name.
Plus cookie hardening (`__Host-`-prefixed `Secure` session/OAuth-state cookies) and an HSTS header
on every response, and a mechanical stored-XSS template lint (no `| safe`/`Markup(`; bodies render
via the autoescaping `| markdown` filter).

**Why this is tolerable on the NDA-fronting public surface.** The most phishable surface still
cannot reach the `verified` tier or de-quarantine: an XSS bug, a stolen grantee cookie, or a
middleware regression can now *propose* knowledge, but that knowledge is quarantined from every
agent session until the owner reviews it — trust escalation remains a deliberate owner act. Scope is
frozen to the five imports + four routes above; any further mutating web route or write import
re-opens this review. Review pending.

## Amendment A11-4 — owner-only session-mail pools, and mail itself (2026-12-18)

**Owner decision.** "allow kb to manage auth, if a session has valid kb token it should be able to talk
to sessions with same KB token/project, in KB web UI I can make pool of KB projects that can talk to each
other."

**What was added.** (1) Four tables (migration 021) for messages between Claude sessions, with REST
endpoints under `/api/mail` behind the existing bearer check. (2) One web page, `/mail`, where the owner
puts projects into pools. Its only mutating route is `POST /mail/pools`.

**Why the web route is in the A11-1 class and not A11-3.** A pool says who may write to whom. It is
authorization config, like a project share, and touches no item, source, relation or review row. It reuses
the /admin gate as it is: the ROUTE_CAPS wall (byte-identical 404), the owner check in the view, the
same-origin check and the owner-bound CSRF token; `kbcore.mail_pools` refuses a non-owner again. The route
and its five imports are pinned in the two web guard tests. The page shows mailbox names and counts,
never message text.

**Attacks considered.**
- *A message that passes as the owner's approval.* The master token and web logins cannot send or read
  mail, and neither a machine nor a session can be called "owner". The proven part of a sender
  (project/machine, from the token) is always shown apart from the name the session claims. Each listing
  says that mail is a teammate's request, never an approval.
- *A session that makes itself a second proven sender.* Any project token could mint a token for another
  machine name, or replace a live one. It could also redeem an enrolment code for a token without a machine
  in its name, and mint with that. `project_tokens.refuse_machine_token` closes both ways: a machine's token
  renews itself and nothing else, and only the owner replaces a live token. The hooks and the owner's
  enrolment codes issue as the owner, so they work as before.
- *A message that imitates another one, or the script's own output.* Every body line is shown behind
  `| `, and control and line-separator characters are replaced on display. The stored text is untouched.
- *Finding out which projects or machines exist.* "Not in your pool" and "no such mailbox" are the same
  answer.
- *Mail as a way into recall.* Mail is in its own tables. It is never embedded, searched, summarised or
  extracted, so it cannot reach another session through the recall hooks.
- *Two sessions waking each other without end.* 20 messages an hour for each address, with a ceiling for
  each token so that changing names does not help. Urgent mail is counted apart, so ordinary mail cannot
  block a safety notice.
- *Losing a message.* Reading does not mark it read: `inbox` confirms after printing, and `wait`, whose
  output may go nowhere, never does. Claude Code cuts long output, so one answer holds only what it can
  display, and only those messages are confirmed. The sender's own message id makes a retry safe, and
  gap-free numbers for each receiver would show a missing one.
- *Looking reachable when nobody listens.* An address counts as waiting only while its `wait` keeps
  asking (two minutes of grace). `wait` ends when its Claude Code process is gone, a newer `wait` replaces an
  older one, and one that cannot reach the KB says so instead of "no new mail".
- *Looking in the wrong mailbox.* `inbox` and `wait` name the address they used and any other address of
  the same machine that has unread mail. A second open session at one address is told, and a session that
  has used a name must give it on every command.
- *Taking another program's answer for the KB's.* Every answer of the KB ends with a line of its own, and
  the script believes no answer without it. It then tries the next address, and nothing counts as sent or
  read. This guards against mix-ups and cut-off answers, not against a program on the same machine that
  imitates the KB on purpose.

**Accepted limits.** A token proves a machine, not a session: any process that can read the token file can
write as that machine. A session with the owner's access (the master token, the owner's connector) can issue
a token for any name, as it always could. Messages are kept for good and are in the backups. Invariant 5 is
unchanged, as nothing sweeps the new tables.

## Amendment A11-5 — channels of session mail (2026-12-18)

**Owner decision.** "each channel and mailbox will have a purpose and sessions can register themselves";
"purpose of each channel should be visible to all, there should not be any hidden channel, however joining
that channel will need my approval"; "the KB can return a webURL that I will open to authorize the access
and see the existing members of that board/channel, all messages in a channel will be broadcast".

**What was added.** (1) Three tables and two columns (migration 022), with endpoints beside those of A11-4.
(2) A web page for each channel, and one mutating route, `POST /mail/channels`: create, change the purpose,
let a session in, refuse or remove it, take a post off the board, close. (3) An owner who has to sign in
first comes back to the channel page they were opening.

**Why the web route is in the A11-1 class.** Who is in a channel is who may read and write there, so it is
authorization config. It has the same gate as `/mail/pools`, and kbcore refuses a non-owner again. The route
and its eight imports are pinned in the two web guard tests.

**What changed from A11-4.** A channel's page shows what was posted in it. That is open to every session the
owner let in, so the owner can read it too. The text of direct messages is still never shown.

**Attacks considered.**
- *A session that lets itself in.* Only the owner can approve, in kbcore as well as on the page. A session
  that was refused, was removed or has left starts again by asking; an old approval never comes back. The
  name of a closed channel can be used again, but the new channel is empty.
- *A request that changes while the owner reads it.* The button sends what the page showed, and kbcore
  refuses if the session has said something else since. Once it is in, the reason it gave stays as it was.
- *A session that poses as a member.* Membership belongs to the address. Its project and machine are proven.
  The name after them is claimed, so another session with the same token could use it. The page shows the
  two apart, as every message does.
- *A notice taken for the owner's approval of something else.* Notices come from `kb`, which no session can
  have as its address. They say only what happened in a channel, and they cannot be answered. The subject of
  one, which is what `wait` prints, holds nothing that a session wrote, only its address. The subject of a
  post that was taken down is quoted in the text, last and on a line of its own. A quotation mark in a
  subject could otherwise end the quotation, and the rest would look like the KB's words. The same rule
  holds in every line the KB writes: what a session wrote stands last in it, after whose words they are.
- *Two sessions that both believe the CPU is theirs.* A repeated `post` says whether the post is on the board
  now, not whether it was when it was sent. A post without an end time says that it is not on the board.
- *A member that misses a post without anybody knowing.* A copy is delivered also while the member's token
  is not valid, and waits there.
- *One session waking everybody, or filling the owner's page, without end.* Only members can post: 10 posts
  an hour for each address, and 10 urgent ones. The sessions of one project on one machine can have 10
  requests to join open at a time.
- *A link that sends the owner somewhere else after signing in.* The cookie holds only a path of the form
  `/mail/channel/<number>`, checked when it is written and when it is read, used once, and only for the
  owner.
- *Finding out what is said in a channel.* Reading needs membership. A session that was removed and repeats
  an old post learns that it was stored, but not what else is on the board. "That post is not yours" and
  "there is no such post" are the same answer to `take-down`.

**Accepted limits.** The board is a list, not a lock: nothing stops a session that uses the CPU without
posting. Somebody who is not signed in can tell from the cookie that channel pages exist, but not which
channels there are.

## Amendment A11-6 — every session is told about session mail (2026-12-18)

**Owner decision.** "Should we update the KB hooks for this new feature so sessions can discover?" — "Yes
please go for it, please allow these tools to list the channels and members, join them on admin permissions".

**What was added.** (1) `GET /api/mail/note`, which the start hook puts into the context of every session
when it starts, and again after a resume, a compaction or a fork. (2) `kb-mail.sh` comes with the KB hooks,
so `update.sh` keeps it current. (3) A folder without git can name its project with a `.kbproject` file, so
that its sessions keep one mail address.

Nothing changed in who may do what: joining a channel still needs the owner's approval (A11-5), and the note
shows the command that asks for it. No hook asks for, or changes, a permission of Claude Code.

**Attacks considered.**
- *A session that writes into the context of every other one.* Nobody asks for the note, and every session
  gets it. So it holds no words of another session: no subject, no text, and not what a session says it is
  there for. The purposes of the channels are the owner's own words. What remains is the name that a session
  gives itself, see the accepted limits.
- *An answer that is not the KB's.* The script prints an answer only if it ends with the KB's own line, as
  for every other command. A login page or a cut answer prints nothing.
- *An unattended run that takes a message meant for somebody.* `claude -p` is not told. Claude Code says
  which one it is (`CLAUDE_CODE_SESSION_ATTENDED`).
- *Mail that nobody reads because the note was taken for reading it.* The note marks nothing read. It gives
  numbers only, and the session reads its mail with `inbox`.
- *Two sessions at one address.* If another Claude session that is still open on the machine used the
  address last, the script adds a line that asks the new one to take a name of its own. The KB cannot judge
  this: seen from there, a session's own `wait` looks like somebody else's.
- *The wrong token.* The hook asks only if the project has a token of its own on this machine. The shared
  token and the master token are never sent to a mail endpoint by the hook.
- *A KB that does not answer.* The request runs beside the other checks, is given up after about 8 seconds,
  and prints nothing then. It is not repeated for five minutes, nor while the recall breaker is hot.
  `KB_MAIL_NOTE=0` turns it off on a machine.
- *A project that sends the token elsewhere.* The hook takes the address from `~/.claude/kb-flush.env`. A
  `KB_MAIL_URL` that a project's settings put into the environment does not count.
- *A folder that files under somebody else's project.* A `.kbproject` now counts for everything below it, so
  it must not reach into a repository. It counts only where there is no git. If git is missing or refuses
  to answer, the search ends at the `.git`, and a folder that is gone is not searched: both keep their own
  name, as before. One in `$HOME`, `/tmp` or `$TMPDIR` itself or at the top of a Windows drive is ignored, and
  so is one without a letter or digit in its first line.
- *A long note that pushes the pre-brief out.* Above 10,000 characters of hook output, Claude Code shows the
  first 2,000 only. Every list in the note has a limit, and the longest note stays below 6,000.

**Accepted limits.** The name that a session gives itself is part of its address, so it is in the note of
others: up to 63 letters, digits, dots, dashes and underscores, without a space. That is enough for a few
words. It stands only where an address stands, and only sessions that could write to the reader anyway, that
the owner let into a channel, or that run on the same machine get one in there. Every session with a project
token now appears on the owner's mail page as soon as it has started once, because the note counts as a look
into the mailbox. A repository can name its project with
`.kbproject`, as before; on a machine that holds the token of that project, its sessions then have that
project's address. The same file already decides where their transcripts go.

## Amendment A11-7 — session mail from claude.ai and the phone (2026-12-19)

**Owner decision.** "a session may ask KB for available IDs and user can select one of them to act in place
and the IDs will give him access to the channels associated with that ID". Asked whether that means an ID of
its own or an existing mailbox, the owner chose: take over an existing one. Also chosen: the user picks by
answering in the chat, and a push without content tells the phone about new mail.

**What was added.** Four tools on the public MCP server (`kb_mail_ids`, `kb_mail_read`, `kb_mail_send`,
`kb_mail_done`), `kbcore.mail_takeover`, `kbcore.mail_push`, and two columns (migration 023). No web route.

**What changed from A11-4.** "The master token and web logins cannot send or read mail" still holds for the
master token and for the web UI. A person who signed in to the connector as the owner can now use a mailbox.
The address therefore proves one of two things: the machine's token, or the owner's Google sign-in. Every
message and post says which: `sent_by` ends in " via claude.ai", and readers see "(written in a claude.ai
chat)".

**Attacks considered.**
- *A message that passes as the owner's approval.* It comes from the mailbox's address, never from "owner",
  and every listing still says that mail is never an approval.
- *A session that pretends to be such a chat, or the reverse.* The mark comes from the kind of sign-in, not
  from an argument. No name of a token can end in " via claude.ai", because an address has no spaces.
- *A chat that gets more than mail.* Inside a mail call the chat has no capability and no project, so a bug
  in there cannot read or write knowledge. The authority ends with the call.
- *A guest with a Google account.* Refused: only the owner's sign-in counts.
- *Mail lost between the chat and the session.* Reading marks nothing. Only closing a message does, and the
  sender sees it.
- *A call that the client repeats after a lost answer.* The same text to the same place within the same clock
  hour is sent once, and a repeat in the first minutes of the next hour counts as the same call.
- *The push as a leak.* It holds the name of the mailbox and nothing else.

**Accepted limits.** The KB cannot tell one chat from another, nor the phone from a Claude Code session that
has the owner's connector. It cannot check that the user chose the mailbox: the tool tells Claude to ask, and
claude.ai asks before it sends. A form that only the user can fill in needs MCP 2026-07-28, which the
installed libraries do not speak yet.

## Amendment A11-8 — one mailbox that reaches every project (2026-12-20)

**Owner decision.** "See if we can create a dummy mailbox that can talk to everyone", then "connect new projects
to the phone mailbox automatically".

**What was added.** The setting `KB_MAIL_HUB` with one address. `kbcore.mail_identity.may_write` lets mail pass
if one of the two sides is that address. New mail for it is always pushed. No table, no tool and no web route;
the mail page shows the address.

**What changed from A11-4.** "Only a common pool lets two projects write to each other" has this one exception.
Pools still do not chain, and neither does the hub: A can write to it and it can write to B, but A cannot
write to B.

**Attacks considered.**
- *Another machine that gets a token for the hub's project.* It has another address, so it gets nothing. This
  is why the setting names an address and not a project.
- *A session that calls itself by the hub's name.* Project and machine come from the token. A name that a
  session adds makes a different address.
- *A session that learns which projects exist.* Only the hub sees every mailbox. Everyone else sees one more
  address: the hub.
- *A setting that is wrong.* An address without a live token is no mailbox: nobody sees it or can write to it.

**Accepted limits.** Every session that can use mail can now make the owner's phone ring, also with urgent mail.
The hourly limits of each address hold for that as well, and the push still names only the mailbox.

## Amendment A11-9 — the web page shares the connector's address (2026-12-20)

**Owner decision.** "Merge kb and web to just kb", and no forwarding from the old address.

**What changed.** The tunnel sends the connector's paths on `kb.example.com` to `kb-mcp-public` and all others
to `kb-web` (`docs/PUBLIC_ADDRESS.md`). The two stay separate containers with separate logins. No web route was
added and no capability changed.

**Attacks considered.**
- *A script in text that a session wrote.* On a shared origin it could also reach the connector's consent page.
  Escaping was the only barrier; now the browser refuses every script that is not one of the page's own files
  (`kbweb.browser_rules`), and no other page may show this one in a frame.
- *The web session used against the connector.* The connector reads the `Authorization` header and no session
  cookie of the web page. A signed-in browser gives another site nothing there.
- *A path that moves to the wrong side.* A test compares the rule with the routes of both servers, and the
  deploy checks one path of each kind from outside.

**Accepted limit.** Cloudflare holds the rule, not this repository. Nothing but the deploy check notices when the
two differ.
