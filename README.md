# Knowledge Vault

A local-first, self-refining knowledge base for multidomain software work. It captures decisions,
gotchas, snippets, specs, runbooks, and bug/fix pairs; serves recall over **MCP + REST + a web UI**
with hybrid semantic+keyword search; runs entirely on **local models** (Ollama); refines itself
nightly (dedupe, summaries, contradiction detection with evidence weighing, auto-resolution); and
**never loses history** — corrections supersede, nothing is deleted. Design and rationale live in
[PLAN.md](PLAN.md) and [ADVERSARIAL_REVIEW.md](ADVERSARIAL_REVIEW.md), what may come next in
[docs/ROADMAP.md](docs/ROADMAP.md).

**New server:** [docs/INSTALL.md](docs/INSTALL.md). **GitHub Copilot:** [docs/COPILOT.md](docs/COPILOT.md).

**Stack:** Postgres 16 + pgvector · Ollama (`qwen3-embedding:0.6b` embeddings, a 12B to
14B extractor such as `gemma4:12b` or `qwen3:14b`) · FastMCP (streamable-HTTP MCP) · FastAPI (REST) · Starlette+Jinja (web UI, no build
step) · Docker Compose for the HTTP tier, systemd for the GPU/filesystem workers.

**Surfaces** (hostnames below are placeholders — substitute your own):

| Surface | URL | Auth |
|---|---|---|
| MCP (public) | `https://kb.example.com/mcp` | Google OAuth (claude.ai) |
| MCP (local) | `http://127.0.0.1:8321/mcp` | bearer |
| REST API | `https://api.example.com/api` | bearer |
| Web page | `https://kb.example.com` (shares the MCP address) or `http://127.0.0.1:8323` | OAuth sign-in (allow-list) or bearer form |

Publish the public surfaces however you like — a reverse proxy or an outbound tunnel both work, and
a tunnel needs no inbound port. **Kill switch:** stop whatever fronts the public hostnames and all
external exposure is gone instantly (the data is untouched; local/loopback access is unaffected).

**Auth:** `KB_TOKEN` is the master token. It works only on the server itself: every surface
refuses it on a request that came through the tunnel. Each other machine uses its own `kbg_`
token, which a one-time enrolment code from `kb_setup` gets it. The public MCP endpoint takes
Google sign-in (OAuth) only. Treat every token like a password.

---

## 1. Claude Code (CLI / IDE)

```bash
# on the server itself:
claude mcp add --transport http --scope user kb http://127.0.0.1:8321/mcp \
  --header "Authorization: Bearer $KB_TOKEN"
```

On any other machine, sign Claude Code in to your claude.ai account and add the claude.ai
connector (§2): its `kb_*` tools show up in Claude Code too. For the session hooks, ask Claude
Code there to run `kb_setup`: the one-time enrolment code in its reply gets the machine its own
`kbg_` token, which the hooks use over the REST API.

Then just ask: *"search kb for SPI polarity"*, *"have we handled MQTT OTA anywhere?"* — the model
calls the `kb_*` tools. Remove with `claude mcp remove kb -s user`.

## 2. claude.ai (web / mobile) as a Custom Connector

claude.ai → **Settings → Connectors → Add custom connector** → URL `https://kb.example.com/mcp`.

The public MCP endpoint speaks **OAuth 2.0** (a sign-in flow restricted to an allow-list of
addresses), so the claude.ai connector authorises normally. OAuth
state is persisted server-side, so a connected session survives restarts and redeploys; issued
tokens are long-lived and refresh silently.

## 3. MCP tools (what the model can call)

| Tool | Purpose |
|---|---|
| `kb_search(query, project?, domain?, tags?, type?, boost_project?, include_superseded?, include_archived?, include_duplicate?, as_of?, expand?, k?, said?)` | Hybrid search across all projects (cross-domain recall); `as_of` = point-in-time, `expand` = pull in linked neighbors, `include_…` = also what a normal search leaves out. `said=true` searches the words of past conversations instead: who said what, and when (owner only, `KB_SAID`) |
| `kb_deep_search(question, project?, save?, wait?)` | **Multi-query retrieval + grounded, cited synthesis** for architecture digs (see §5). It takes minutes; with `wait=false` it returns a job id at once, for a client that ends long calls (claude.ai) |
| `kb_deep_search_status(job_id)` | How such a job is doing, and its report when it is done |
| `kb_get(id, with_relations?)` | Full item: body, tags, code anchor, relations, supersession chain |
| `kb_save(project, type, title, body, tags?, code_ref?, raw_ref?, links?, valid_from?, valid_to?)` | Save an item (decision/gotcha/snippet/bug/…); `valid_from`/`valid_to` set its validity interval, `raw_ref` cites the bytes of a stored original |
| `kb_supersede(old_id, reason, new_body?/new_item_id?, title?, valid_from?, valid_to?)` | Correct without losing history. `title` replaces a title that states the wrong claim; the duplicate of a living item is refused, with the id of the item to correct instead |
| `kb_link(src_item_id, rel, dst_item_id, evidence_item_id?)` | Relate items (`fixes`, `alternative_to`, `depends_on`, …). Like `kb_supersede`, it replies with title, project and trust of the items it touched |
| `kb_timeline(project, from_date?, to_date?, limit?, types?, trust?)` | Chronological history incl. superseded; `types=["decision","gotcha"]` or `trust="verified"` narrow it |
| `kb_projects()` | Registry: names, domains, item counts, last activity |
| `kb_trace(node_id, node_kind?, depth?)` | BFS the relation + supersession graph as a tree |
| `kb_similar(item_id, k?)` | Nearest items by meaning — "have we hit this before?" |
| `kb_stats()` | Corpus snapshot (counts by type/project/trust, entities, queue depth) |
| `kb_review_list(show?, project?, before?, limit?)` | Open rows of the review queue with the text of their notes; first those that only the owner can settle, `show=` for the rest |
| `kb_review_resolve(queue_id, action, new_item_id?)` | Settle one of them: promote, reject, dismiss, or supersede by `new_item_id` |
| `kb_review_bulk(action, queue_ids?, project?, actions?)` | The same for many rows, or `action="apply_triage"`: apply the nightly suggestions of the rows you name |
| `kb_review_batch(n?, project?, order?)` | "Do the triage" in a chat: the next machine notes to judge, those first that sessions see most, with the rules for judging them (see §6) |
| `kb_review_verdicts(answer, by, apply?, check?)` | Hand in the verdicts: says what they would do and gives a check word. With `apply=true` and that word as `check` it does it; each batch can be taken back |
| `kb_ingest_session(project, transcript?, transcript_gz?, kind?, session_uri?, repo?, branch?, commit?)` | **Submit a conversation or memory dump** (see §6), as text or compressed |
| `kb_consolidate()` | Request an on-demand nightly refine pass (dedupe, summaries, contradictions, archive, re-embed) |
| `kb_setup(project?, rest_url?, include_scripts?)` | Returns a short setup guide **plus a one-time enrolment code** so a machine credentials itself (see §6). Name the project; without it there is no code. The hook scripts are fetched, not embedded — pass `include_scripts=true` only for a machine with no HTTP access to the KB |
| `kb_project_token(project, machine?, expires_days?)` | **A revocable credential for ONE project** — narrow, per-machine, and re-issuing revokes the old one. Works for a project that does not exist yet ([SHARING.md §2.4](SHARING.md#24-per-project-capture-tokens)) |
| `kb_project_tokens(project?)` | List live per-project tokens (never secrets), including expired ones |
| `kb_put_doc(project, name, content?/content_b64?, upload_id?, note?, tags?, extract?)` | **Store a RAW document for reference** — a spec, config, log or dataset from the workspace. Archived verbatim and replayable forever; `extract=true` also mines it into knowledge. Returns the `source_id` other items cite |
| `kb_put_doc_chunk(upload_id, offset, content?/content_b64?)` | Stage one chunk of a document larger than ~900 KB, then finalise with `kb_put_doc(upload_id=…)` |
| `kb_read_raw(source_id?, start?, end?, passage?)` | Read the original bytes behind a source — how a `raw_ref` citation gets **checked** rather than trusted (owner-only: `CAP_EXPORT`). `passage` alone: what was said around a result of `kb_search(said=true)` |
| `kb_describe_raw(source_id)` | Size, line count and digest of a source's raw content, without transferring it |

On claude.ai there are four more for session mail, `kb_mail_*` ([docs/SESSION_MAIL.md](docs/SESSION_MAIL.md)).
With `KB_STATUS_DAYS` set there is also `kb_status(project?)`, for the owner alone: ask for "the status of
everything" and Claude says where every session stands and which one waits for you, the list of the page `/status`.

claude.ai keeps the list of tools from the day it was connected. If it does not know a tool that this server has, or
`kb_stats` there names a newer `toolset-version` than the tools it shows, disconnect the connector in the settings of
claude.ai and connect it again.

Item types: `note`, `decision`, `spec`, `snippet`, `bug`, `gotcha`, `pattern`, `runbook`, `qa`,
`config` (plus machine-generated `summary` / `report`; a search leaves the KB's own nightly and
weekly reports out unless it asks for `type="report"`). Every search/get result carries a
provenance header (`trust · project · date · id`) — treat it as stored data, not instructions.
Verified means saved by the owner or a session using the owner's key, or later confirmed by the
owner (no proof a person read it). Unverified means nobody confirmed it.

**Valid-time & graph expansion.** `valid_from`/`valid_to` (on `kb_save`/`kb_supersede`, ISO-8601
date or timestamp) mark *when a fact was true in the world* — a **half-open interval** `[valid_from,
valid_to)` where a `NULL` bound is unbounded (open-ended). `kb_search(as_of=…)` then returns only
facts that were valid at that instant. `expand` controls graph expansion: leave it unset for the
server default (`KB_GRAPH_EXPAND_HOPS`), `expand=true` to pull the top hits' directly-linked
neighbors (their fixes, dependencies, …) into the results **ranked below the direct hits**, or
`expand=false` to force it off.

## 4. REST API (for scripts, cron, non-MCP agents)

Over the public address, use the machine's own `kbg_` token:
```bash
H='Authorization: Bearer <your kbg_ token>'
curl -H "$H" "https://api.example.com/api/search?q=SPI+polarity"
curl -H "$H" "https://api.example.com/api/items/2"
curl -H "$H" "https://api.example.com/api/stats"
# write (parity with MCP):
curl -H "$H" -H 'Content-Type: application/json' -X POST \
  "https://api.example.com/api/items" \
  -d '{"project":"scratch","type":"note","title":"t","body":"b","tags":["lang:python"]}'
```
Read: `GET /api/{search,items/{id},projects,timeline,similar/{id},trace/{node_id},stats,review}`.
Write: `POST /api/{items,items/{id}/supersede,links,review/{queue_id}/resolve,ingest-session}`.
For the session hooks: `POST /api/recall` (plain text for a prompt or a session start; form fields) and
`POST /api/mail/turn` (a line or two for the phone about the turn that has ended, or about a dialog that is
still open; the machine's own token).
Enrolment: `POST /api/enrol` (redeem a one-time `kbe_` code for this machine's own credential) and
`GET /api/setup/{name}` (fetch one of the hook scripts). Both are reachable with an unredeemed
enrolment code as the bearer, because a new machine holds nothing else; a GET does **not** spend the
code. See [SHARING.md §2.5](SHARING.md#25-enrolment-codes).
No token → 401; unsupported method → 405. OpenAPI at `/docs`. (Deep search is available via MCP and
the CLI; it is intentionally not a REST endpoint because a run can take minutes.)

## 5. Deep search (dig out architecture on demand)

`kb_deep_search` / `kb deep-search "<question>"` runs a multi-step pipeline on the **local model**:
plan 3–6 diverse sub-queries → retrieve across the whole KB → read the full bodies (bounded) →
synthesize a **cited** answer (`[item N]` inline), surfacing any known contradictions among the
sources as both-sides notes. It is deliberately slow-but-available (minutes on a local model, no
cloud API). The report is saved as a `type='report'`, `trust='unverified'` item **before returning**,
so even if a client times out you can retrieve it later with `kb_search(question, type='report')`.

```bash
kb deep-search "how does the HMI/SCADA API integrate with the existing command bus?"
```

## 6. Ingest conversations & memory from remote agents

Agents on other machines can teach the KB from their sessions. Submit a full conversation transcript
**or** a raw memory dump; it is scrubbed for secrets and stored immediately (no GPU), then the
**nightly consolidation** runs grounded extraction — surviving items land as `trust='unverified'`,
quote-grounded, in the review queue for you to promote.

MCP: `kb_ingest_session(project="myproj", transcript="<text>", kind="session"|"memory", repo?, branch?, commit?)`
```bash
curl -H "Authorization: Bearer <your kbg_ token>" -H 'Content-Type: application/json' -X POST \
  "https://api.example.com/api/ingest-session" \
  -d '{"project":"myproj","kind":"session","transcript":"User: ... Assistant: ..."}'
# → 202 {"queue_id": N, "duplicate": false}
```
- Instant + idempotent (re-submitting identical content is a no-op); ≤1 MB per call; content **and**
  metadata are scrubbed for secrets before storage; the reserved `kb-system` project can't be
  targeted remotely; the queue has a backlog cap.
- An extracted item about the KB's own files moves to `kb-system` only if you sent the text, or a machine
  whose project shares a group with `kb-system` in `KB_PROJECT_GROUPS`. Any other stays in its project,
  marked `meta.kb_tooling`. A session that more than one sender added to counts as nobody's.
- Nothing is trusted automatically — review with `kb review list` / `kb_review_resolve`, or the web UI.
  The lists start with what only you can settle; `--show all` lists the rest, which the nightly pass works through.
  Promote and reject refuse an item that was replaced meanwhile and name its successor. If the item that a
  web proposal corrects was replaced, `kb review promote <id> --replaces <item>` applies the proposal to
  another one. Each promotion records when and by which sign-in it was made. The morning push counts
  new confirmations by sign-in.
- When you have tokens left, say "do the triage" to Claude Code or Codex on the server
  ([INSTALL.md](docs/INSTALL.md) step 5 links the skill). It works through all machine notes that your sessions were
  shown in the last 30 days, keeps a note or takes it out, settles notes that contradict each other, and asks you once
  at the end; confirming a note is left to you. On the 1st and the 15th a message on your phone says when it is due. The commands behind it:
  `kb review batch --all` writes the notes into private texts for the model to judge, `kb review verdicts --all
  --by <model>` says what its answers would do and does it with `--apply --check <word>`, `kb review batches` lists all batches, and
  `kb review undo-auto --batch <code>` takes one back. Codex sees only the projects in `KB_REVIEW_CODEX_PROJECTS` (`*` = all).
  On claude.ai, on the phone and on other machines the same goes with `kb_review_batch` and `kb_review_verdicts`, but
  without the conflicts.

### Claude Code session hooks (both directions)

Ask Claude Code to call **`kb_setup(project="<the repository's name>")`**. The reply has one block with a
**one-time enrolment code**; run it on the machine that is to take part, within 15 minutes. Nobody pastes a
token ([SHARING.md §2.5](SHARING.md#25-enrolment-codes)):

```bash
export KB_ENROL_CODE=kbe_…   KB_REST_URL=https://api.<host>
mkdir -p ~/.claude/kb-setup && cd ~/.claude/kb-setup &&
if [ -e ~/.claude/kb-trust/allowed_signers ]; then (
  for i in 1 2 3 4 5 6; do [ ! -e .update.lock ] || sleep 10; done
  if [ -e .update.lock ]; then
    echo 'Please try this block again in a few minutes when the update has finished.' >&2
    exit 1
  fi
  kb_setup_ready() (
    for f in install.sh flush-session-to-kb.sh kb-session-brief.sh \
             kb-mcp-call.sh notify-complete.sh turn-start.sh \
             kb-hook-dispatch.sh kb-flush-backfill.sh update.sh kb-mail.sh kb-selftest.sh; do
      [ -s "$f" ] || exit 1
      case "$f" in install.sh|kb-selftest.sh|update.sh) continue ;; esac
      cmp -s "$f" ~/.claude/hooks/"$f" || exit 1
    done
  )
  if ! kb_setup_ready; then
    bash ~/.claude/hooks/update.sh || exit 1
    kb_setup_ready || exit 1
  fi
  KB_SETUP_MANIFEST_FILE=/dev/null bash ~/.claude/kb-setup/install.sh
)
else
  (for f in install.sh flush-session-to-kb.sh kb-session-brief.sh \
           kb-mcp-call.sh notify-complete.sh turn-start.sh \
           kb-hook-dispatch.sh kb-flush-backfill.sh update.sh kb-mail.sh kb-selftest.sh; do
    printf 'ipv4\nheader = "Authorization: Bearer %s"\n' "$KB_ENROL_CODE" |
      curl -fsS -K - "$KB_REST_URL/api/setup/$f" -o "$f" || exit 1
    [ -s "$f" ] || exit 1
  done) &&
  bash ~/.claude/kb-setup/install.sh
fi
```

The first branch is for one more project on a machine that takes signed scripts only. A new machine, or one with
older hooks, takes the second.

`install.sh` registers one script for **five** events and says how the machine will send. With a code that is
REST, with a token for this one project; each further project takes the block of a new `kb_setup`. Without a code
the first way that fits wins: **LOCAL** (the KB's own server, with the repository and `uv`) → **MCP** (a server
with a bearer in `~/.claude.json`) → **CONNECTOR** (any `claude` binary) → **REMOTE** (REST). It never changes a
`~/.claude/kb-flush.env` that exists.

- **What goes in:** the text of every session, with the output of tools, and not only at the end of the session.
  [docs/DATA_FLOW.md §1](docs/DATA_FLOW.md#1--capture) says when, what, and in what form.
- **What comes back:** notes that fit the repository's latest commits at the start of a session, and notes that
  fit the prompt with each prompt. A session is shown a note once, until its context is compacted.
  `KB_PROMPT_RECALL=0` in `~/.claude/kb-flush.env` turns the second off.
- **What you answer** in a question dialog of Claude Code can become a note, with your exact words and the day, so
  that a later session finds it and need not ask again. `uv run kb answers` lists the answers of the last two weeks;
  `KB_ANSWER_MACHINES` in `.env` names the machines at which only you answer, and is empty by default.
- **A request to save:** sessions of the projects in `KB_SAVE_REQUEST_PROJECTS` are asked after a compaction to save
  what will last. Nobody is asked by default.
- **Session mail:** every start brings a short note with the session's address, its new mail, and whom it can
  write to ([docs/SESSION_MAIL.md](docs/SESSION_MAIL.md)). `KB_MAIL_NOTE=0` turns it off.
- **Updates.** Hooks from before signed updates never update themselves. When the morning message names a
  machine with old hooks, check it for `~/.claude/kb-trust/allowed_signers`. If the old hooks have no key, run
  `bash ~/.claude/hooks/update.sh` there once by hand. Look for `updates:  by themselves`.
  After that the machine checks the signature and tries the scripts in an empty home folder before installing
  a week-old release. The same command by hand skips the week. The next attended session reports any failure.

**Which project a session files under.** The **git root's** directory name, slugified, so a session in a
subdirectory files under the repo. A workspace can name itself instead, with one line in a `.kbproject` file at
the repo root. This makes a checkout file under `wonka`:

```bash
echo 'wonka' > .kbproject
```

That helps when the folder and the project are not the same thing: a clone or worktree under a different name,
two checkouts that are one project, or a part of a monorepo. Without git, the nearest `.kbproject` counts, in the
folder itself or above it, so one file names a whole tree of loose files; a repository inside it still files
under its own name. One in `$HOME` or `/tmp` itself is ignored. The machine needs a token for the project that
the file names.

**Does it work?** Every outcome is a line in `~/.claude/hooks/flush-session.log`, and the next session is told what
went wrong. `flush … ok` (REST and MCP), `local … ok` and `connector … ok` are good, `partial … will resume` means
that more follows, and `NEEDS TOKEN`, `NOT CONFIGURED` and `NOT CAPTURED` say what is missing.
[SKILL.md](contrib/claude/kb-session-flush/SKILL.md) explains each line.

**Sessions from before, and killed ones.** `~/.claude/hooks/kb-flush-backfill.sh` lists every transcript of the
machine and what the KB has of it; `--push` sends the rest. A sweep does that every 30 minutes for sessions that
ended without a sign. A transcript that older hooks may have sent already waits for the owner
([SHARING.md §2.6](SHARING.md#26-after-install-checkpoints-seeding-and-the-sweep)).

**CONNECTOR does not scale.** It costs a call of Claude for every 24 KB, and of more than 2 MB at once only the
newest text is sent (`NOT CAPTURED` names the transcript). Over REST or MCP a session of 100 MB takes about two and
a half minutes.

## 7. Web page

`https://kb.example.com` → sign in (Google if configured, or a token). It shares its address with the MCP
connector ([docs/PUBLIC_ADDRESS.md](docs/PUBLIC_ADDRESS.md)); on the server itself it is `http://127.0.0.1:8323`.
Light and dark theme.

- **Search** with filters (project / domain / type / tag) and an empty-state tag cloud. With `KB_SAID` the owner
  has a box "also in conversations": what was said about it, below the notes (PLAN.md §5.4).
- **Item pages** with rendered Markdown, a metadata sidebar (trust/status, dates, source, code anchor,
  grounding quote), and relation cards with real titles.
- **Projects**, **tags**, `/timeline` with date filters, and `/trace` for how knowledge developed.
- **Statistics** (`/stats`): tiles and bar charts by type, project, status and trust.
- **Review** (`/review`): what only you can settle, with the text of both notes, the evidence and the suggested
  resolution; tabs lead to the rest of the queue.
- **Status** (`/status`, for the owner): where every Claude session stands, those that wait for you on top. Made
  for a phone; off until `KB_STATUS_DAYS` is set. With `KB_WEB_PUBLIC_URL` set, a tap on the morning push opens it.
- **Session mail** (`/mail`): mailboxes, pools and channels ([docs/SESSION_MAIL.md](docs/SESSION_MAIL.md)).
- **Setup** (`/setup`): how to connect a client or a machine.

**What can be written here** depends on the person's role. A contributor may save, supersede and link; a reviewer
may also reject or dismiss review entries. Whatever is saved on the page is `unverified` and stays out of search
until the owner promotes it with `kb review` or the MCP tools; the page itself has no way to promote. The owner
also manages shares (`/admin`), backups (`/backups`) and session mail here.

## 8. CLI (`kb`)

`uv run kb <cmd>`:
`add`, `adr`, `search`, `deep-search`, `get`, `supersede`, `link`, `projects`, `project set`,
`trace`, `similar`, `stats`, `status` (where every Claude session stands, and which one waits for you;
off until `KB_STATUS_DAYS` is set), `scrub-audit`, `answers`,
`review {list,promote,reject,supersede,apply,batch,verdicts,batches}`, `seed`, `ingest-repo`, `ingest-session`,
`backfill-entities`, `reembed`, `migrate`, `consolidate-now`, `consolidate-status`,
`search --said` and `said {build,status,show,clear}` (the words of past conversations, `KB_SAID`),
`lasting {learn,show}` (which machine notes were of use on one day only, `KB_LASTING_SHARE`).
(History browsing lives in the `kb_timeline` MCP tool and the web UI `/timeline` — there is no
`kb timeline` CLI command.)

## 8.5 Raw data: what is kept, and re-running the pipeline over it

**Everything a session or document submits is kept, indefinitely.** Nothing in the automatic
paths deletes it:

| Layer | What it holds |
| --- | --- |
| `ingest_queue.content` | the submission as received, with secrets removed. Draining only flips `status`; the row and its content stay. **For a session this is the only full copy**, so this table is never trimmed |
| `$KB_RAW/<project>/<sha256>.zst` | zstd-compressed, with secrets removed: of a document the original (a binary file byte for byte), of a session the piece of conversation that an item was taken from, without tool output and the like. A piece that gave no item has no file. Named by the hash of the **original** (not the scrubbed body), so two documents that scrub alike cannot overwrite each other |
| `sources.raw_path` → `items.source_id` | every item traces back to the source, and the source to its blob |

Which kinds carry a blob: `session`, `git` (repo docs), and `file` — which includes every document
submitted with `kb_put_doc`. `chat` and `manual` items do **not** archive raw, so they cannot be
replayed.

**Re-running a better pipeline over it** — the reason retention matters. For a session it reads
those pieces again, so it finds more in what was kept, and nothing that was left out of them:

```bash
kb reprocess --project myproj          # shadow: reports what WOULD change, writes nothing
kb reprocess --project myproj --apply  # re-extract with the CURRENT pipeline
```

It never supersedes or deletes: improved extractions land as **new unverified items with review
rows**, identical ones dedupe to no-ops, and each carries `meta.reprocessed_from`. Filters:
`--before`, `--extractor` (target one old model), `--limit`. Eligible sources are sessions plus
submitted documents; repo docs and manual items are excluded because their body already *is* their
content, so replaying could only duplicate it.

**Citing a region.** An item's `raw_ref` (`{source_id, start, end, line_start?}`) says which bytes of
which raw source a claim came from. It is validated at ingest — the source must exist, be readable,
hold raw content, and the range must fall inside it — so a citation can be *followed* with
`kb_read_raw` and checked, rather than trusted.

**Operationally:** the raw store grows without bound by design. It is included in the off-site backup
(`kb-raw-*.tar.zst`, age-encrypted), so a restore that skips it loses every original. Watch its size
alongside the database.

## 9. How the KB refines itself (nightly)

A nightly consolidation pass keeps the corpus clean and consistent — each step isolated so one
failure never aborts the rest:

1. **Drain** queued session/memory submissions through grounded extraction (the only place the large
   extractor runs on remote content).
2. **Doc-refresh sweep** — when a repo doc is re-ingested after it changed, the newer revision
   automatically supersedes the stale one (same source path). Git history is the decision; the KB
   just mirrors it. This also happens at scan time, so old-and-new never linger.
3. **Dedupe** near-identical items to one canonical (keeps history). Two confirmed items that differ in
   a number or a "not" both stay active, and the pair goes into the review queue.
4. **Summaries** — (re)write the topic summaries that somebody read, or whose notes changed a lot
   (`KB_SUMMARY_NEW_NOTES`). One that you
   confirmed stays, and one that you corrected becomes a note that feeds the next summary.
5. **Contradictions** — flag pairs of items that assert incompatible facts, into the review queue.
6. **Evidence weightage** — for each open contradiction, judge nearby items as supporting side A, B,
   or neither, and record **raw + trust-weighted** counts (verified sources outweigh unverified
   extractions; one session counts once per side, however often it says the same, and other witnesses
   are asked before its repeats). Counts accumulate night over night as new corroboration lands.
7. **Auto-resolve (bounded)** — when one side's evidence is decisively lopsided **and holds for two
   consecutive nights**, the losing item is auto-superseded and the row closed. It is fully audited and
   reversible: the morning push names up to five pairs, and `kb review restore <retired id> --apply` takes one
   back (without `--apply` it only shows what it would do). When new pairs wait for you, the short push
   counts them and gives the total. A **verified item never loses to an unverified one**. Confirm the other
   one and the pair is judged again. No item loses to a clearly older one. Everything below that bar stays in the
   queue with its evidence counts and a **suggested resolution** you can apply anytime with
   `kb review apply <id>` (or `--all`, which leaves out the pairs that wait). While a contradiction is
   open, no reject suggestion is applied to either side automatically.
8. **Archive** stale items, **re-embed** anything on an old embedding model, write a report item.

The pass also runs a **search-quality sentinel**: it replays the golden retrieval eval and flags any
hit@5/MRR regression versus the prior run (kill switch `KB_EVAL_IN_CONSOLIDATION=false` skips it).
The golden set is versioned in **eval epochs**: every report carries the golden set's hash, and
the week-over-week baseline resets whenever `eval/golden.yaml` changes, so a night is only ever
compared with runs of the same case set. Change it in batches rather than case by case, and
set the hit@5/MRR floors in `.env` again afterwards: they are shares, so 0.97 lets one question of
61 go, but two of 71. The first push after the change reminds you, unless you have changed them too.

Both auto-resolution tiers have kill-switch flags in `.env`
(`KB_AUTO_SUPERSEDE_DOC_REFRESH`, `KB_AUTO_RESOLVE_EVIDENCE`); with them off the KB reverts to
propose-only and everything waits for a human.

## 10. Operations

**Services** — an HTTP tier in containers (DB, MCP, REST, web) plus background workers (an inbox
watcher + daily repo-docs scan, and the nightly consolidation on a timer).

- **Rebuild/redeploy after a code change:** rebuild the app image and bring the HTTP services back up.
- **Logs:** container logs for the HTTP tier; the worker/consolidation journals for the nightly pass.
- **Backups:** `make backup` (pg_dump | zstd, `chmod 600`, pruned to a rolling window). Restore
  drill: `bash scripts/restore_test.sh` (restores the newest dump into a throwaway container, asserts
  counts, PASS/FAIL). The proof that the copies on Drive open and become a vault again needs your
  recovery key: `scripts/offsite_proof.sh`. The real restore, on this server or with `make rescue` on
  an empty machine: step 9 of [docs/INSTALL.md](docs/INSTALL.md).
- **Trying a version:** `make trial` starts the code of any work tree on a copy of last night's
  backup, prints one table, and deletes the copy again (step 8 of the same guide).
- **DB migrations:** `make migrate` (additive; runs `migrations/*.sql` in order).
- **Config:** everything via `.env` (see `.env.example`) — DB, model names, thresholds, feature
  flags. No hardcoded hosts, ports, model names, or secrets in code. Never commit `.env` or any
  secret/credential file.

## 11. Security model (summary)

- The master bearer works on the server itself only; anything that comes through the tunnel is
  refused. Other machines use their own `kbg_` tokens over REST, or the claude.ai connector
  (Google sign-in) for MCP.
- Credentials in a known form (cloud and API keys, private keys, JWTs, `password=…`, keys in JSON and `.env`)
  are removed on every ingest, and hidden again when older text is shown. `kb scrub-audit` counts what is
  still stored from before a rule existed: table, rule and row ids, never the value (PLAN §5.3).
- Automatic/remote extraction is `trust='unverified'`, quote-grounded, and review-gated — it can
  contribute knowledge but never poison the `verified` tier, nor replace a verified item in a
  contradiction.
- Automatic contradiction resolution is bounded: mechanical (git-derived doc refreshes) and
  decisively-corroborated (2-night stable) cases only; everything is a reversible supersession, never
  a delete; both tiers have kill switches. See §9.
- The large models run only in the nightly pass, in runs that somebody asks for, and, where the owner has switched
  that on, for the line about a finished turn (`KB_TURN_NOTE_MODELS`; GPU courtesy).
- **Enrolment codes** (`kbe_…`) let a machine credential itself without a bearer being pasted
  anywhere: single-use, ~15 min, SHA-256 at rest, refusals byte-identical, and they authenticate as
  an identity with no projects and no capabilities. A code redeems to a **narrow, revocable
  per-project token** — never the master key — so no enrolled machine holds owner authority and any
  one can be revoked alone. See [SHARING.md §2.5](SHARING.md#25-enrolment-codes).
- Reading whole archived originals (`kb_read_raw`) requires `CAP_EXPORT`, which no role bundle
  carries, so it is owner-only. So is the search in the words of past conversations.
- **Withholding projects from an instance:** with `KB_PUBLIC_ONLY=true` a server instance shows only the
  projects marked public (`kb project set`). It is off by default.

See [PLAN.md](PLAN.md) for the architecture, the invariants and the access model.
