# Data flow — capture to briefs

How knowledge moves through the Vault. Short version; the code comments carry the depth.

## The big picture

```mermaid
flowchart TB
  subgraph CAPTURE["1 · Capture"]
    H["Claude Code hooks<br/>(before a compaction, at the end,<br/>after a long reply, the sweep)"]
    S["kb_save / kb_put_doc<br/>(MCP · REST · CLI)"]
    W["Web UI writes<br/>(quarantined 'pending')"]
    R["Repo scanner + inbox<br/>(docs / ADR / README only)"]
  end

  subgraph QUEUE["2 · Durable queue"]
    Q["ingest_queue<br/>scrubbed · deduped · ≤1 MB rows<br/>coalesced by (project, session)"]
  end

  subgraph NIGHTLY["3 · Nightly (00:45, backup 00:30 first)"]
    D["DRAIN — refill loop, longest-waiting first<br/>cohort 30 · token-fitted windows<br/>ensemble extract → quote gate →<br/>cluster → corroborate/judge → ingest"]
    T["TAIL (3 h reserved)<br/>triage · auto-apply rejects ·<br/>contradictions · summaries · evidence ·<br/>dedupe · doc-refresh · expiry · re-embed ·<br/>eval + digest → ntfy"]
  end

  subgraph STORE["4 · Store"]
    I["items (immutable, supersede chains)<br/>sources (trust) · chunks (1024-d) ·<br/>relations graph · raw archive + offsite"]
  end

  subgraph SERVE["5 · Serve"]
    SR["kb_search — hybrid<br/>vector + FTS → RRF → rerank"]
    DS["kb_deep_search<br/>multi-query → cited report"]
    B["Session briefs<br/>SessionStart pre-brief ·<br/>per-prompt recall · contradictions"]
  end

  H --> Q
  S --> Q
  S -->|"direct knowledge"| I
  W -->|"pending until owner promotes"| I
  R -->|"verified, at once"| I
  Q --> D
  Q -->|"answers of the owner in dialogs,<br/>every 10 min, no model"| I
  D --> I
  T --> I
  D --> T
  I --> SR
  I --> DS
  SR --> B

  GUARDS["Guards: noon deadline (weekdays), 10 h before Monday ·<br/>battery pause (&lt;200 V) · tail reserve ·<br/>boot catch-up · 90-min reaper"]
  GUARDS -.-> NIGHTLY
```

## 1 · Capture

**The session hooks** send the text of Claude Code sessions, from every machine that was set
up for it (README §6). They do not wait until a session is over:

| When | What goes out |
|---|---|
| Before a compaction, and at the end of a session | Everything new |
| After a reply, in the background | The same, once 4 MB are new and 5 minutes have passed since the last time, or 64 KB and 30 minutes |
| Every 30 minutes, the sweep | What was left: sessions that were killed or slept through their end, once the file has been quiet for 5 minutes |
| After every reply, where `~/.claude/notify.env` names a channel for the phone | Claude's last message, for the line that the phone shows (PLAN.md §7.2). The KB keeps neither. It is sent also while the KB has these lines switched off; `KB_TURN_NOTE=0` in that file stops it |
| When a dialog has been open for three minutes, in the same place | The dialog: its questions with the choices, or the plan. The KB sends back the line for the phone and keeps neither. The same switch stops it |

REST and MCP send the transcript **with the output of tools**, including file contents that
Claude read and command output. The nightly models read only what people and agents said, but the
whole text is stored. Before that the server takes out credentials in the forms that its rules know
(PLAN.md §5.3); one in no such form is stored. A line stays valid JSON. Text from before a rule
keeps what it held; that is hidden when the text is shown, and `kb scrub-audit` counts it.

A machine that was not set up sends nothing. Where a token is needed and missing, the next session
is told how to get one. The transcripts of sub-agents are not sent. Nor is a conversation that a
program held (`claude -p`) in a folder that is no project, where the machine needs a token for it
and has none.

To stop the hooks, move their settings away: `mv ~/.claude/kb-flush.env ~/.claude/kb-flush.env.off`.
From then on they send nothing and ask for nothing, in open sessions and by the timer too. Once the
file is back, the text from in between is sent. The KB's tools stay on: switch them off in `/mcp`.

The settings in `kb-flush.env` decide how each machine sends, the KB's own server too.
With `KB_REST_URL` the text goes over **REST**, as on this server. With `KB_MCP_URL` it goes over
**MCP** where a bearer is taken. MCP takes precedence when both addresses are set.
Pieces of 700 KB end at a line and a checkpoint per session says how far the KB has it. With
either address the owner's machine with the KB checkout (`KB_REPO`) can make a token for a new
Git project by itself. Another machine gets each one with a one-time `kbe_` code.

Two other ways send only before a compaction and at the end. On the server `KB_DIR` takes precedence
over both addresses. This is **LOCAL**, which queues plain text from disk without a token. It leaves
no session state for `/status`, no speaker for the passages and no mark of what a fork copied, so
the words can be read again. **CONNECTOR** goes through Claude at one call for every 24 KB.

**Other doors.** `kb_save` stores one note. `kb_put_doc` stores a document, which is only read for
notes with `extract=true`. What somebody writes on the web page waits until the owner approves it.
The daily scan of the repositories (documents only: the KB is no code index) and the folder
`~/kb/inbox` store documents at once, as `verified`, because a person wrote or put them there.

## 2 · Queue

One durable table. Rows are deduped by content hash, capped at 1 MB, and
coalesced per `(project, session)` after a quiet period — so one session becomes
one job, never a cross-project blend. A session that is never quiet (always-on)
drains once its oldest row has waited `COALESCE_MAX_WAIT_HOURS` (20 h): one piece
a night, and rows that land meanwhile wait for the next.

When `KB_INGEST_MAX_PENDING` rows wait (20,000), the next one is refused with 429. Nothing is lost by
that: the text stays on the machine that sent it, and its hooks try again. The morning push warns
from 80 % on. A full queue raises a `KB ALERT` and shows on `/status`.

A fork begins with a copy of everything that was said before, each record written anew with
`forkedFrom` (the session and the message it was copied from), so no hash sees the copy. For copies
that arrive over REST or MCP, `kbcore.session_copies` counts a record with its original if a
piece of that one arrived after the record was written. A piece that holds nothing but such
copies is answered like a repeat and not stored, also when the queue is full; from any other
one the night leaves them out. A fork of a fork passes a record on, until it is read once, where
it was written. An original that the KB does not know changes nothing: then the copy is read.
On 24 December 2026 this was 8.6 of the 18.8 million characters that waited. The report counts
it (`copied_rows`, `copied_mb` in `resend_summary`, `copied_chars` in `transcripts`).

With `KB_STATUS_DAYS` set, a piece with a session number also leaves the session's last words in
`session_states`, for the owner's list of all sessions (PLAN.md §7.2). No model reads that table.

The rows of a session flip together, after its last window. A session that was cut off
part way keeps what was read: the first row carries `extract_checkpoint`, a short hash of
the text of every finished window (with `upto_id`, the newest row it covers, and `cut`, if they
were read without the program's own sentences, see §3). The next run
skips each window whose exact text is there and reads the rest, so a quiet session that
grew costs only its new text. A session that is still being written is first cut back to
`upto_id`; its later rows are the next piece. A window that changed, or was cut elsewhere
after a change of `num_ctx`, is read again.

**Answers in question dialogs do not wait for the night.** Every ten minutes kb-worker reads the
rows behind its marker (`$KB_STATE_DIR/answers.json`), 500 numbers at a time, and makes a note of
each answer from a machine in `KB_ANSWER_MACHINES`: one search for its address
(`dialog:<id of the call>#<place>`), one embedding call, one transaction, no language model. Each
run starts 50 numbers further back, because a row can appear after one with a higher number.
Without a marker, or when another machine is named, it reads the last 14 days again, and the
addresses keep copies out. When the embedder is away, the marker stays where it is. The night still
reads the same dialogs, but it leaves these notes alone: neither the search for duplicates nor the
one for contradictions sees them, and triage is not shown them.

## 3 · Nightly

**Reading a transcript** (`kbcore.session_records`): about one percent of it is words. They are
the text of `user` and `assistant` records, a `queued_command` attachment (whatever arrived while
the session was working: a typed message, an agent's report, a message from another session) and
the questions and answers of a dialog. Measured over two weeks: 60 % of the words are summaries
after a compaction, 13 % messages between sessions, 13 % what Claude answered, 11 % agents'
reports. Of a task notification only an agent's report is read; a command that ended, or a line
that a watched command printed, is tool output. A few pieces a week hold no words at all: they are
closed without a model and marked (`closed_unread`), so that `requeue_extracted` can
bring back exactly these. The format is Claude Code's own and can change with any update, so a
piece over 100 KB without a word fails like one that cannot be read, and a night with more than
0.2 MB in such pieces, or in pieces of over 1 MB with under 0.1 % words, is an ALERT. What Claude
Code writes down about its own requests (`api-request-blob` and the like, since December 2026 a
quarter to a third of all new text) is left out of these sizes, because it repeats the talk. So is
what tools return: a chat that looks at pictures all day has megabytes of them beside its words.

With `KB_PROGRAM_TEXT` (off by default) the models do not read what Claude Code itself puts around
those words (`kbcore.program_text`): the tags around a message of another session or of an agent,
with the warning after it; the tags around a pasted text; the reminders of the program and the note
about the open file; the sentences around the summary after a compaction; the size of an image; and
the line that calls foreign text data. Such a sentence goes only where it fills a line, word for
word; what Claude wrote and the lines that somebody marked in the editor stay as they are. The
model, the check of the quotes and the stored source see the same text. What the hooks send stays
whole in the queue; `kb ingest-session --queue` puts only the words there, already without these
sentences. A piece that held nothing else is closed unread. A session that was half read when the
setting changed is read to its end in the form in which it was begun, because its finished windows
are known by their text.

**Drain** (GPU-heavy, first): refills cohort-by-cohort. First comes who has waited
longest since the last turn, or since the arrival. A long session gets
30 windows, then every other one has its turn, then it goes on. Each session is split into token-fitted windows (at most 6,233 tokens by `cl100k`; a prompt past
`num_ctx-1` is cut to ~`num_ctx/2`, system prompt first — so windows are *measured*). A window is
filled line by line up to that limit, because each one costs a full round of models; only a
line above the limit is cut inside. A window also holds at most 43 KB
(`MAX_BYTES_PER_TOKEN`), which only padding and ruled lines reach: other tokenizers count
those far higher than `cl100k`. When the main model answers a window with nothing that can be
used, the notes of the others count. One that cannot be read is left out, and the rest of the
session is read.
After three nights with no window read in between the session is given up and named in the push,
with the number of windows that were not read. Three extractors run
**model-major** (each model loads once per cohort — 0.017 loads/call measured).
Extracted items must quote the transcript verbatim (fuzzy repair ≥ 0.95) or are
rejected, also when a repaired quote changes a number or a negation, or when the quote is
too short to point at a passage: 15 characters for prose, less for a setting
(`num_ctx=16384`) or a command that the note repeats. Cross-model clusters corroborate;
singletons face a judge, which is asked a second time when it gives no verdict. Survivors
ingest as `unverified` + a review row. One about the KB's own tooling is filed under
`kb-system` only if the owner sent the text, or a machine of a project in that group;
rows of several senders under one session address count as nobody's.

**Tail** (reserved 3 h): triage suggests keep/reject per row (500/night, 300 on weekdays;
first what the second judge doubted, up to half of a batch, then what a session was shown,
the latest first, then the oldest; the judge sees similar notes of the same project only);
**reject suggestions auto-apply** after a 3-day cooling window (accessed items and
both sides of an open contradiction excluded, with the copy that a side was folded into;
duplicates only within one project and never across a pair the cross-project twin linker
already joined; cluster-winner closes share the same cap; everything undoable);
contradiction pairs are judged (budget-fitted prompts) with a per-pair memory (never re-pay
a verdict; no verdict = re-asked), starting each night behind the project the last scan
reached; stable suggestions auto-resolve at streak 2 (one session
= one vote per side, its repeats asked last; a verified item that would lose to an unverified
one, or one that the owner brought back, is held for the owner); summaries (what somebody read, or what changed a lot; verified ones stay), evidence, dedupe, doc-refresh
supersede, 30-day quiet expiry (capped at 500/night by default, `KB_REVIEW_EXPIRE_CAP`, oldest first; untriaged and
reject-suggested rows never expire, nor those worth the owner's yes, and the batch is undoable), re-embed, then the eval sentinel
and a report with all the counts. The **ntfy digest** to the owner is short after a good night.
A full queue, a failed step, models that did not answer, signs of a session read twice, a search
alarm or a backup problem that no failed unit has paged send the full, high-priority `KB ALERT`.
If no report is written for 48 hours (a day more over a weekend), `kb-worker` sends an alert.

**Capacity** in the report includes the queue's text in and out (7-day rates,
days until it is empty, MB read tonight) and Ollama's own timing of every reply, per step and
model (`kbcore.llm_meter`; meta `capacity` and `llm_time`). The drain's model seconds per MB
read is the number to compare before and after a change to the pass. The backlog counts the same
windows the drain would read, skipping those already done. If that takes over three minutes, or over one
on battery, it uses the estimate from bytes. The seven-day drain deficit stays empty until the reports
reach six days back.

**Guards**: hard noon deadline on weekdays; a weekend is one long read that stops 10 hours before
Monday (`KB_DRAIN_WEEKEND_TAIL_HOURS`), so that the steps after it end before Monday's pass; battery
pause when grid < 200 V (any dip in last 5 readings), tail reserve, boot
catch-up after power loss (a battery pause resumes only before the weekday
deadline), 90-min liveness reaper. Stopping anywhere is safe: rows stay `pending`;
the queue **is** the checkpoint.

## 4 · Store

Items are immutable — corrections go through `supersede()`, automation only
flips `status`, nothing is ever deleted (that rule recovered 114 MB once). Trust
lives on sources. Verified means saved by the owner or a session using the owner's key,
or later confirmed by the owner (no proof a person read it). Unverified means nobody
confirmed it. Documents, and the pieces of conversation that items were taken from,
are archived on disk and pushed offsite nightly
(age-encrypted, by the 00:30 backup; the one after the pass stays on the server), so a better
pipeline can read them again later. The full transcripts are in the queue's rows only.

## 5 · Serve

`kb_search`: vector leg (HNSW, `iterative_scan`) + full-text leg, fused with
RRF, reranked by the sidecar (fed best-chunk evidence). Trust breaks ties. An answer of the owner
says that it is one and ranks like a confirmed note.
A long prompt is searched as text by its 12 rarest words, and `or` or a dash in it
is no search operator unless it also has a double quote or an upper-case `OR`; the minus of
a number and a ruler of dashes never are.
Without the embedder the text matches still answer, and the result says so.
Graph expansion and `as_of` (valid-time) are opt-in. `kb_deep_search` plans
sub-queries and synthesizes a cited report on the local model.

The same hooks close the loop: a new session starts with notes that fit the repository's
latest commits, and every prompt brings the notes that fit it (PLAN.md §7.2). In a project where the
owner's answers became notes it is also told to look for one before it asks its user to decide
something. In the projects that the owner names, a session is asked after a compaction to save what
will last. A machine keeps the hooks up to date by itself, from releases that this server has signed.

## 6 · What was said (`KB_SAID`, off by default)

`ingest_queue` keeps every transcript, but no search finds a sentence in it. `kb-worker` therefore cuts
the words out of each row of a session into `said_passages`: who said it, when, in which session and
project (PLAN.md §7.1). `said_rows` notes which rows are cut. Both tables are copies without trust or
item number. The nightly pass, recall, the search in the notes and deep search never read them, no note
is made from them, and `kb said clear` empties them. Only the owner can search in them, and has to ask for
it (`kb_search(said=true)`, `kb search --said` or a box on the search page, PLAN.md §5.4).

## Models

| Role | Model | Size / VRAM | Where | Notes |
|---|---|---|---|---|
| Extractor (primary) | `gemma4:12b` | 12 B · ~9.6 GB (+MTP draft) | local RTX 4080 S | primary since 2026-10-26 (union member from 2026-10-25, replacing `granite4.1:8b`; refreshed 2026-09-27 weights). Bench: 33 kept facts @ 0.70 vs qwen3 26 @ 0.50; first production night, blind panel: gemma4-only items kept 0.75 vs qwen3-only 0.41; role benches before the swap: triage, summaries better than qwen3, factored and same-fact judging equal and 2× faster (KB 55032 + the swap decision); `num_ctx` 16384, pinned seed |
| Extractor (ensemble) | `qwen3:14b` | 14 B · ~11.7 GB | local | primary until 2026-10-26, kept as a union member so its facts stay in (it uniquely adds ~1 kept fact/window) |
| Extractor (ensemble) | `gemma3:12b` | 12 B · ~8 GB | local | union member only — failed the judge bench both directions, never judges |
| Secondary judge | `granite4.1:8b` | 8 B · ~5 GB | local | judges primary singletons (probe bench: 7/7 real kept, 6/6 fakes caught); no longer an extractor |
| Judge (factored) | `gemma4:12b` | (same) | local | the primary verifies non-primary singletons; fail-closed. `KB_JUDGE_QUICK=differs` asks one short question without thinking (what does the note say differently) instead of one with. Bench 2026-12-24: of 120 notes with one planted error 33 pass instead of 30, of 382 real notes worth keeping 2 are refused, 1 s a note instead of 6. `differs,facts` adds a second one (what does the transcript say of each fact): 24 pass, 8 are refused, 3 s |
| Contradiction judge + precision gate | `bonsai-2:27b` | 27 B ternary · ~8.9 GB | local | `KB_CONTRADICTION_JUDGE_MODEL` (2026-10-25): on the 92 auto-resolved pairs vs a blind ground truth precision 0.78 vs qwen3's 0.52; `KB_AUTO_RESOLVE_JUDGE_GATE` re-judges (strict three-state) before any evidence auto-retire — no conflict holds the row for the owner; both prompts are fitted to `(num_ctx-6144)/1.15` ≈ 8.9 k cl100k (titles intact, each body's head + an omission marker; the 6,144-token reserve is reply room — the seat thinks before it answers, 600-3,231 tokens measured; KB 55589) and the nightly reads strict three-state too — a no-verdict is counted, never memorized; `kb repair rejudge-oversized` re-asks the pre-fit blind ones |
| Triage / summaries / same-fact twins / evidence / deep search | `gemma4:12b` | (same) | local | follow `KB_EXTRACT_MODEL`; tail steps capped per night; summaries fitted to the drain budget (~6.2 k cl100k, KB 55031); same-fact and evidence prompts to the judge budget (~8.9 k, KB 55589) |
| Embedder | `qwen3-embedding:0.6b` | 0.6 B · ~2.4 GB | **remote RTX 5080** (local fallback; a dead host is skipped for 90 s, by queries for 15 min) | 1024-d; **query prefix required** (hit@5 0.759 vs 0.724 without) |
| Reranker | `Qwen3-Reranker-0.6B` | 0.6 B GGUF | sidecar (llama-server :8324) | take exactly the file that `deploy/system/README.md` names — other conversions score garbage; chunk-evidence fed (hit@5 0.86 → 0.89); host-RAM prompt cache OFF (`LLAMA_ARG_CACHE_RAM=0` drop-in, 2026-10-11: RSS 9.4 GB → 1.8 GB, scores bit-identical after warm-up); runs a **pinned** llama-server copy (`/opt/kb-rerank/llama-0.31.1`, 2026-10-25) so Ollama upgrades never touch it — units in `deploy/system/` |
| Window budgeter | `cl100k` (tiktoken, vendored) | — | in-process, offline | counts tokens for window, summary and judge-prompt fitting; 1.15× margin for the model-tokenizer mismatch (measured for qwen3) |

**Measurements that fixed the shape** (2026-07-18, three real sessions and the golden set of that day; the models
have changed since, the conclusions have not):

- **Embedder:** hit@5 0.759 for `qwen3-embedding:0.6b` with its query prefix, 0.724 for its predecessor `bge-m3`;
  without the prefix it is worse than `bge-m3`.
- **Several extractors, joined, never a vote:** only 29 % of the facts were found by more than one model, so a vote
  would throw most of them away. Together with quote repair this gave about four times as many usable facts.
- **Quote repair:** 62 % of the quotes that did not match word for word could be found in the source at a similarity
  of 0.95 or more. The true passage is stored, not the model's version.
- **A judge is measured before it judges:** `gemma3:12b` rejected real facts and approved invented ones.

GPU rules: **one model slot** (`OLLAMA_MAX_LOADED_MODELS=1`), finite keep-alive
(600 s — never `-1`), 150 W power cap (UPS), model-major cohorts so each load
serves ~58 calls. Embeddings live on the second box so the local slot never
thrashes against a 0.6 B model. A request that has waited 20 s for its model tells the
one on the card to go, and again every 20 s: Ollama itself says so only once, and forgets
it when others keep asking for the old one (`kbcore.llm_slot`). Local Ollama is **0.40.11** (2026-10-25, from
0.31.1; manual tarball install, rollback copy and runbook in
`deploy/system/README.md`). Ollama truncates only a prompt over `num_ctx-1`, cutting it
to ~`num_ctx/2` with the system prompt lost — so drain windows, summaries and the pair-judge
prompts are token-fitted before they are sent (deep search is character-capped).

```mermaid
flowchart LR
  subgraph LOCAL["RTX 4080 SUPER · 16 GB · 150 W · one slot"]
    G4["gemma4:12b<br/>extract · judge · tail"]
    Q14["qwen3:14b<br/>extract"]
    GE["gemma3:12b<br/>extract only"]
    GR["granite4.1:8b<br/>2nd judge"]
    BO["bonsai-2:27b<br/>contradictions"]
  end
  subgraph SIDE["sidecar :8324"]
    RR["Qwen3-Reranker-0.6B"]
  end
  subgraph REMOTE["RTX 5080 (Windows, sometimes gaming)"]
    EM["qwen3-embedding:0.6b<br/>1024-d"]
  end
  LOCAL -->|"phase by phase,<br/>one resident at a time"| LOCAL
  EM -.->|"breaker: local fallback"| LOCAL
```
