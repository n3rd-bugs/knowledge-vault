# hookrig — a hermetic clean-room for the Claude Code ⇄ KB session hooks

Everything we "knew" about the `kb-session-flush` hooks was field folklore: facts
gathered by poking live boxes and filed as unverified KB items. An audit found
roughly two thirds of it wrong — a fabricated stdout contract, an inverted mode
priority, the wrong number of registered events. This rig turns the **corrected**
facts into executable assertions so they cannot silently regress, and gives us a
place to change hook behaviour without touching a production machine.

**A hook fact is only "known" once it is a case in here.** A KB item that no case
pins is a hypothesis. If you learn something new about the hooks, the fact is not
recorded by writing it down — it is recorded by adding a case (see
[Adding a case](#adding-a-case)).

```
make hooktest                       # everything
bash tests/hookrig/run.sh 05 07     # only cases whose name contains 05 or 07 (exit 2: none does)
bash tests/hookrig/run.sh --clean   # also delete the built image(s) afterwards
KB_SKILL_DIR=~/.claude/skills/kb-session-flush bash tests/hookrig/run.sh   # test an INSTALLED copy
```

Exit status is 0 only when every case passes (`XFAIL` — a pinned known defect —
counts as green; see [Known defect](#known-defect-xfail)).

## What it is

| file | role |
| --- | --- |
| `Dockerfile` | clean debian-slim image: bash, curl, jq, python3, git, gzip/coreutils, setsid, ssh-keygen. **No** Claude Code, **no** `uv`, **no** `kb` CLI — the build fails if any appear. Non-root `tester` with its own `HOME`. |
| `stub_server.py` | dependency-free (stdlib) stub serving **both** transports and recording every request to JSONL. Decodes `transcript_gz` so assertions see the real payload bytes. |
| `stub_contract.py` | the submission contract the stub enforces, mirrored from `kbcore`/`kbrest` with the source line cited against each constant — so a drift between stub and server is a reviewable diff, not a silently permissive test. |
| `stub_releases.py` | signed releases of the scripts under test, made with the real `ssh-keygen` when a case asks for one (`stub_release` in `lib.sh`). `tests/test_hook_release.py` compares them with those of `kbcore.hook_release`. |
| `signed_update.sh` | the steps that cases 90 to 94 share. |
| `Dockerfile.<variant>` | a deliberately worse-equipped box, built FROM the base image, selected per case with a `# IMAGE: <variant>` header — see [Image variants](#image-variants). |
| `lib.sh` | assertions plus the fakes each transport precondition needs (`fake_uv`, `fake_claude`, `fake_claude_json`, `fake_kb_repo`), the Windows fakes (`fake_uname_windows`, `fake_cygpath`, `fake_win32_timeout`, `record_nohup`, `expose_setsid`, `expose_flock`, and for the RAW Windows spawn PATH `fake_msys_tr` / `fake_raw_windows_path` — a native `tr` whose lone `/` argument MSYS rewrites to `C:/Program Files/Git/`, plus exit-127 `grep`/`awk`/`perl`/`cygpath`, written to a directory the case prepends to the firing only), the stub knobs (`stub_fail`, `stub_delay`), the sweep clock (`pin_sweep_clock` / `unpin_sweep_clock` → `KB_BACKFILL_NOW`), the stale-copy fixtures (`mk_prefix_copy` — a byte-prefix copy; `diverge_last_line` — same size, last line case-swapped in place) and the sweep-table readers (`sweep_row_count` / `sweep_row_state` / `sweep_row_reason`, a row picked by session id **and** size, since two copies of one session share a session id), `extract_block`, `local_stub` (a relay from `127.0.0.1` in the case's own container to the stub, for a case that runs `kb-mail.sh`, which hands a token only to an https address or to its own machine), and the event builders. Fixtures (`mk_transcript`, `mk_big_transcript`) carry a first-record `"timestamp"` like a real transcript, 1 s ahead of the case clock so a fixture built in the same second as `install.sh`'s `.checkpoints-trusted-since` stamp still reads as *newer*; `RIG_FIXTURE_TS=2020-01-01T00:00:00.000Z` builds a PRE-stamp one. Uses `$RIG_JQ`/`$RIG_PY`, never a bare `jq`/`python3`. |
| `run.sh` | builds the base image + every variant a case asks for, starts the stub, runs each case in a **fresh** container of its image, prints the PASS/FAIL table, cleans up. The skill under test defaults to the repo copy `contrib/claude/kb-session-flush` (override with `KB_SKILL_DIR`). |
| `cases/*.sh` | one file per assertion group. Every case header names the KB fact it pins. |

The stub speaks:

* `POST /mcp` — enough MCP streamable-HTTP for `kb-mcp-call.sh`: `initialize`
  (replies with the `Mcp-Session-Id` **response header**),
  `notifications/initialized`, `tools/call` (`kb_ingest_session`, `kb_search`).
* `POST /api/ingest-session` — the real REST contract, mirrored from
  `src/kbrest/server.py:168`, `src/kbcore/ingest_queue.py:22` and
  `src/kbcore/compress.py:21-22`: `401` (missing/invalid bearer), `422`
  (malformed body, a non-string `session_uri`, or a malformed `flush_*` stamp,
  `src/kbrest/schemas.py:80-87` — string stamps are `fullmatch`ed so a trailing
  newline is refused like the server's anchored pattern; the int check is
  deliberately *stricter* than pydantic lax: `12.0`/`true` are 422 here),
  `400` (empty transcript, over 1,000,000 bytes, bad kind, both transcript
  forms, undecodable gzip), else `202` `{queue_id,duplicate,requeued,permanently_failed}`.
  **Dedupe is keyed like the wave-S server** (KB 33783/34161, `stub_contract.py`
  `Queue.take`): a `kind=session` chunk with a non-degenerate `session_uri`
  starting `session:` is identified by `(session_uri, content_hash)` across
  *every* project — a resend under another project answers `duplicate:true`
  with a null `queue_id`, byte-identical to a same-project repeat (no oracle);
  everything else falls back to the legacy `(kind, project, content_hash)`
  arbiter. The record carries harness-only `dedupe_key` (`session`|`legacy`),
  `duplicate_kind` (`same-project`|`cross-project`|null) and
  `session_uri_normalised`. The eight `flush_*` telemetry fields are recorded
  **verbatim** (a number stays a number, a string a string) plus
  `flush_consistent` (`src/kbcore/models.py:268-274` — recorded, never a refusal).
* `POST /api/recall` — the text for a prompt or a session start, written by the KB
  (`src/kbcore/recall_text.py`; `tests/test_recall.py` holds the stub's `recall_answer` against
  it). The record keeps every form field, the text decoded.
* `GET /api/search` — what the hook asks when a KB does not know that route, mirroring
  `src/kbrest/server.py:93` / `SearchHit` closely enough to exercise the hook's
  url-encoding and bullet formatting (bearer-gated: `401` without it).
* `GET /api/mail/note` — session mail's note for a starting session
  (`src/kbrest/mail_note.py`): one line naming the project and the label it was
  asked for, then `@kb-mail`, the line every answer of the real endpoints ends with.
  The record keeps the bearer that was presented (`401` without one).
* `POST /api/mail/turn` — a line or two about a finished turn (`src/kbrest/turn_note.py`), always the
  same ones; the record keeps the bearer and what Claude said in the event. `POST /push/TOPIC` is the
  push server (`NTFY_URL=$STUB/push`): the record keeps title and text.
* `GET /__requests` (the JSONL record), `POST /__reset`, `GET /__health`.
* `POST /__note` — the body replaces the whole answer of `GET /api/mail/note`, byte
  for byte, until `/__reset`: a login page, a cut answer, or nothing to say.
* A bearer that starts with `kbg_dead` is refused on the setup routes. Every other one may
  fetch the scripts, so a case makes a revoked token by its name.
* `POST /__enrol_project` — the project of the next enrolment codes; `alice:project` makes them
  a person's codes. `GET /api/mail/whoami` answers 200 only for a machine's own token.
* `POST /__fail {"times": N, "code": C}` — the next N ingest-session answers
  (REST, and an MCP `kb_ingest_session` tool call alike) return HTTP C; `C = 0`
  closes the connection with **no** response, which curl reports as `000`.
  Every injected hit is recorded (`status: C`, `injected: C`) so a case can
  count what a retry chain did; an injected failure never consumes the dedupe
  key, so the retried chunk lands as a new row. The gate applies **before the
  bearer check as well**, so an unauthenticated request spends a slot too —
  count `.injected` hits, not `.auth`. Cleared by `/__reset`. A malformed body
  (non-int `times`/`code`) is a `400`, and `lib.sh`'s `stub_fail` turns that
  into a red check on the spot (it checks the HTTP code) rather than a silent no-op.
* `POST /__recall {"status": S, "body": B, "ms": N}` (`lib.sh`: `stub_recall`) — how
  `POST /api/recall` answers until `/__reset`: with another status (404 = an older KB), with
  another body, or after N ms.
* `POST /__release {"age_days": N, "stable": B, "add": {NAME: LINE}, "stranger": B, "alter": NAME}`
  (`lib.sh`: `stub_release`, which sets `VERSION` and `RELEASED`) — signs a release of the scripts
  under test, as if it were N days old, for `GET /api/setup/release`. `stranger` uses a key that no
  machine knows, `alter` hands out another file than the one that was signed. `/__reset` takes the
  releases away; then the KB signs nothing. The key lasts as long as the stub.
* `POST /__delay {"ms": N}` — every ingest answer is held N ms; the env
  `RIG_DELAY_MS` on the stub sets the default. The Windows lane's case 08 arms
  its 12 s think-time per step with `stub_delay 12000` (an endpoint call) and
  restores the default with a bare `stub_delay` afterwards. `{}` (= `lib.sh`
  `stub_delay` with **no** argument) and `/__reset` restore that env default;
  `stub_delay 0` is a literal zero and removes a lane's think-time until reset.
  Malformed `ms` → `400` → `stub_delay` fails loudly like `stub_fail`.

## The hermetic guarantee

This is the part that is not negotiable — hook folklore was gathered against
production, and a sub-agent once truncated the live schema. So:

1. **No egress.** Case containers run on a `docker network create --internal`
   network. There is no default route: not to `kb.example.com`,
   `api.example.com`, `127.0.0.1:8321/8322/8323`, the live Postgres, or the
   internet. The only reachable service is the stub, started by `run.sh`.
   The live KB hostnames are additionally pinned to `127.0.0.1` via `--add-host`.
2. **No host mutation.** The host's `~/.claude` is never mounted. `install.sh`
   runs **inside** the container against a container-local `HOME`, so no host
   `settings.json`, `hooks/`, or `kb-flush.env` is ever created or edited.
   `run.sh` fingerprints those host files before and after the run and fails
   loudly if anything changed.
3. **Read-only skill.** The skill directory is mounted `:ro`, as is the rig
   itself. Case 00 asserts both, plus 1 and 2, and runs first — if it fails, no
   other result in the run means anything.
4. **Fresh HOME per case**, and fresh sub-`HOME`s within a case, so every
   `install.sh` is a clean-room install. Nothing carries over between cases
   except the stub's record, which each case resets.
5. **No database, ever.** The stub holds its record in a tmpfs file. The rig
   never runs `make migrate`, `docker compose up`, or `pytest`.

## The cases and what they pin

| case | pins | KB item |
| --- | --- | --- |
| `00_hermetic_isolation` | the guarantees above, as assertions | — (rig fact) |
| `01_mode_priority` | `install.sh` picks **LOCAL → MCP → CONNECTOR → REMOTE**, first precondition wins; LOCAL needs *both* a `pyproject.toml` dir *and* `uv`; MCP auto-discovery only accepts a `~/.claude.json` server whose **key** matches `/kb\|knowledge/i` *and* carries a `Bearer`; REMOTE is an unconditional placeholder fallback that ignores `KB_REST_URL` in the environment; an existing config is never re-authored | **1151** (corrects **519**, which claimed CONNECTOR was the default) |
| `02_four_events` | exactly **six** events, each with ONE entry, the dispatcher `kb-hook-dispatch.sh` with the event's name behind it (several hooks on one event lose stdin on Windows); their matchers (`SessionStart` names every kind of start, `PreToolUse` only the two tools that open a dialog) and their timeouts | **14508** (replaces the two scripts of **1152**) |
| `03_idempotent_install` | three installs leave exactly one KB entry per event; pre-existing non-KB hooks, matchers and unrelated settings survive; an existing `kb-flush.env` is not clobbered | — |
| `04_flush_no_json_contract` | the flush hook prints **nothing** to stdout — no `{"status"`, no `"queued"`, no JSON at all. Success is a *log line* in `flush-session.log`, written by the detached child | correction to the fabricated **1073** |
| `05_mcp_transport` | `initialize` → `notifications/initialized` → `tools/call`; session id arrives as a **response header** and is echoed on later requests; tool is `kb_ingest_session`; payload travels as `transcript_gz` and decodes byte-identical; project = slugified `cwd` basename; a wrong bearer fails loudly and does not advance the offset | — |
| `06_chunking_row_cap` | a >1 MB delta is split into sequential ≤900,000-byte windows, each cut on a **line** boundary, each individually valid JSONL, each under the 1,000,000-byte row cap; concatenation reproduces the input byte for byte; one MCP session per chunk | **1154** |
| `07_offset_checkpoint` | second flush of an appended transcript sends only the appended bytes; a flush with nothing new makes **no** request at all; the offset key is the `session_id`; a corrupt offset restarts rather than wedging | — |
| `08_remote_contract` | REST mode end to end: 202 happy path, 401 on a wrong bearer (offset not advanced, session unharmed), empty transcript stopped by the hook itself; plus the server contract asserted directly (401/422/400/202 and the 202 body keys) | — |
| `09_recall_noise_controls` | `kb-session-brief.sh` skips slash commands, <12-char prompts and stopword-only prompts ("Yes please review and update"), fires on a substantive one, suppresses a repeat within the 600 s window (normalised query), honours `KB_PROMPT_RECALL=0`; `SessionStart` briefs on `startup` but not `resume`/`compact` | — |
| `10_never_silent_failure` | an unreachable MCP/REST endpoint → exit 0, empty stdout, an explanatory line in `flush-session.log`, offset untouched — and the next `SessionStart` surfaces that failure; garbage input is an inert no-op | — |
| `11_guard_always_on` | `KB_HOOK_GUARD` is checked on line 14 of **both** hooks, before the config is even read: guarded firings do no work in **MCP and LOCAL** modes and on both brief events. Every assertion is paired with a positive control | correction to the inverted **885** |
| `12_incomplete_config_silence` | an incomplete transport config (`KB_REST_URL`/`KB_MCP_URL` with an empty `KB_TOKEN`) logs a `NOT CONFIGURED` line instead of being a permanent silent no-op, and the next `SessionStart` surfaces it | **1174** |
| `13_connector_chunking` | CONNECTOR relay byte contract, with a **recorder standing in for the model** (`CLAUDE_BIN` is just a path): a 60 KB delta relays as sequential `KB_CONNECTOR_CHUNK` windows, each cut on a **line** boundary and individually valid JSONL, the chunks reassemble **byte for byte**, the offset reaches EOF, the firing logs a truthful `ok bytes=` (never `partial`), the child is invoked headless with a tool allowlist and no permission bypass, and a drained transcript re-sends nothing | — |
| `14_connector_caps_and_resume` | every way a CONNECTOR firing stops EARLY still leaves the session **resumable, never truncated**: `KB_CONNECTOR_MAX` caps a `PreCompact` firing (logged `partial` + `per-firing cap reached`, never `ok`) and later firings drain the rest with no re-send or loss; `SessionEnd` **ignores** the cap and **keeps the offset file at the transcript size** (flipped 2026-09-11 — it used to assert the file was retired, on the false "recycled id" premise; session UUIDs are resumed, never recycled, and the deletion is what made every resume re-send from 0); a refused chunk advances the offset by exactly the accepted bytes and is retried verbatim; `Error`/`NOTOOL`/no-id replies all count as failure; a still-being-written partial line is held on `PreCompact` but **sent** at `SessionEnd` (connector arm) | **33783**, **34161** |
| `15_large_transcript` | the flush loop at scale over REST: a 12 MB delta drains in one firing byte-for-byte across ~30 chunks each ≤ 1,000,000 bytes; `KB_FLUSH_MAX` caps a `PreCompact` firing (`partial`, never `ok`) and repeated firings drain the rest exactly once; `SessionEnd` lifts the cap and **keeps the offset file at the transcript size** (flipped 2026-09-11, same fact as case 14); a single 2 MB line does not stall the loop; growth after a flush is picked up next firing; shipped defaults are `KB_FLUSH_CHUNK` 700,000 / `KB_FLUSH_SEND_MAX` 950,000 / `KB_FLUSH_MAX` 200 MB (C2) | **33783**, **34161** |
| `20_no_jq_python_fallback` *(image: `nojq`)* | a box with **no jq** (and no sudo): install succeeds on the **python3** backend, the mode chain (incl. MCP auto-discovery from `~/.claude.json`) still resolves, every event registers, MCP **and** REST flushes really submit; and install.sh's jq merge vs its python merge produce a **byte-identical** `settings.json` from the same seeded input (foreign hooks, unicode, mixed types preserved) | **1173**, **1152** |
| `21_no_json_tool_loud` *(image: `nojson`)* | **no jq and no python3**: install **fails loudly** with a sudo-free remedy (names `~/.local/bin`, the co-location path and `KB_JQ`; never `apt install`) and writes no `settings.json`; a flush **and** a brief fired in that state exit 0, print nothing, and each append a rate-limited `NOT CONFIGURED` line the pre-brief lifts into the next session | **1174** |
| `22_colocated_jq_and_kb_jq` *(image: `nojson`)* | backend-chain links 2 and 3 on a box with no JSON tool at all: a jq **beside the hooks** and `KB_JQ=/path/to/jq` each make install + flush + recall work, and the installer propagates that jq into `~/.claude/hooks/` so the box survives losing `KB_JQ` | **496** |
| `23_windows_simulation` *(image: `winsim`)* | faked `uname -s`=MINGW + `cygpath` + a Win32 `timeout.exe`: hooks register as `bash.exe` + `args[0]` for every event (never a bare `.sh`), a `C:\Users\First Last\...` transcript/cwd converts and submits, the Win32 `timeout` is probed-then-**refused** (recall still returns hits), and detach falls back to `nohup` — with `setsid` restored as the positive control; `kb_is_windows` reads `$OSTYPE` **first** (`OSTYPE=msys`/`cygwin` is Windows while the real `uname` says Linux; `linux-gnu` is not) | **1153**, **496**, **1152**, **40411** |
| `24_paths_with_spaces` | a `HOME` **and** a project dir containing spaces: install, jq co-location, PreCompact flush, SessionEnd delta flush, offset file, per-prompt recall and pre-brief all work; `"kb hook rig"` slugifies to `kb-hook-rig` | — |
| `25_no_cygpath_fallback` *(image: `winsim`)* | Windows **without cygpath**: the pure-shell `C:\` -> `/c/` conversion keeps the flush working, `install.sh` still registers a spawnable command (`$EXEPATH`-derived, else bare `bash.exe`), plus unit assertions on `kb_winpath` extracted from the *installed* hook; the fallback is **pure bash** — sourced from `install.sh` with an MSYS-converted native `tr` first on PATH and `$OSTYPE` unset, `C:\Users\x\a b.jsonl` → `/c/Users/x/a b.jsonl`, mixed separators convert, a UNC `\\srv\share\f` and `/c/already/posix` pass through, and `tr` is never called | **1153**, **40411** |
| `29_offset_lifecycle` | the offset lifecycle (C1/C8, App. B writer invariant): SIZE=0 is *unreadable*, not shrank (no clobber, no drain, bearer and CONNECTOR arms); a trailing partial line is HELD on every bearer event incl. SessionEnd; `0 < SIZE < offset` logs `reason=shrank`, restarts at 0 and the 0 LANDS on disk (the planted past-EOF offset is written BEFORE the transcript, so the transcript is never older than its checkpoint — that is a frozen `behind` copy since wave C.2, case 46); a drained SessionEnd KEEPS the offset at SIZE and a resume sends only the delta; `kb_state_sweep` retires a session's state only when the offset is > 30 d old (or, with no offset, its `.seen` breadcrumb is > 90 d old — case 48) AND the transcript is gone under BOTH `$HOME/.claude/projects` and `$CLAUDE_CONFIG_DIR/projects` (a `.retry` beside it, or no offset at all -> a loss note); an unseeded pre-stamp transcript is refused (0 requests, `<okey>.unseeded`, one line per 24 h) and `KB_FLUSH_ALLOW_UNSEEDED=1` sends it; a stamp-less box gets a stamp created as *now*; **a corrupt/empty offset file is refused as `unseeded … (offset unreadable: <path>)`** — same marker, same rate limit, the file untouched, Stop closed, never `restarting from 0` — and `kb-flush-backfill.sh --seed <sid> 0` makes it flow (stage 3 A1) | **33783**, **33784** |
| `35_branch_seed` | the branch/fork seed (C1, App. C): a fork = parent bytes + N lines seeds at the parent size and sends ONLY its own lines (one `branch of <parent8>: seeded offset=` line, `flush_offset` = the seed); a pre-stamp parent still seeds (the branch check runs before the timestamp rule); a divergent fork under `LC_ALL=C` (cmp says `char N`) seeds at the last newline BEFORE the divergence; the seed is capped at what the parent checkpointed (an unflushed parent seeds nothing -> the timestamp rule); **a shared prefix whose last newline lies > 1 MB behind it** (a 1.3 MB record, diverging 1.2 MB in) seeds at THAT newline — the snap is the backfill's `bf_snap` arithmetic (newline count + `head -n N`), never `tail -n1`, which uutils coreutils 0.8.0 truncates to 983040 bytes (stage 3 A2) | **33784** |
| `26_portable_block_identity` | the shared portable block appears exactly once per script and is **byte-identical** across all four, is sourceable standalone, and its jq/python3 backends agree primitive by primitive (field read, object build incl. a file-sourced value, validation, URL encoding) | — |
| `31_stop_gate` | the Stop gate (C5, hybrid_v1 §2.2, App. D): an idle Stop makes **0 requests and no log line** (no pin, no `.gate`, nothing below the gate runs); an OPEN Stop with a cached pin makes **no `git` call in the parent** (a `git` shim records the caller's session id: gate → cached pin → token file → detach; the git context, `hook_version` and the log rotation are the detached child's); the size path opens at 4,000,000 pending bytes + 300 s since `.last` and a second open inside the interval is blocked; the age path opens at 65,536 bytes + 1800 s (1000 s does not; 10 KB never); `.gate` is stamped by the parent, `.last` by the child at drain start; a `.gate` newer than `.last` (parent killed before the detach) closes the gate for one interval; a `.retry` marker at give-up (n >= 20) suppresses the age path, below give-up with its back-off elapsed it opens the gate and the drain removes it, inside its back-off it holds even 4 MB; a refused (unseeded, pre-stamp) session refuses once on its first open Stop and every later Stop is closed by `.unseeded` (zero requests, no line, no `.gate`); `.sweep.trigger` is touched on a closed Stop once per `KB_SWEEP_INTERVAL` and ONE `kb-flush-backfill.sh --auto` run is detached with it (an `--auto`-aware stand-in backfill records the runs and logs nothing, so the case is green with or without C7's backfill); **no token auto-mint on Stop/SessionEnd** — with no token on the owner box those firings log `no token yet: the auto-mint is deferred to the next PreCompact/Backfill firing`, never NEEDS TOKEN / NOT CONFIGURED — and on PreCompact the mint runs in the detached child (parent < 1.5 s, minted bearer on the wire); a `subagents/` transcript is ignored on every event; dispatcher `Stop) flush-session-to-kb.sh:3 notify-complete.sh:11` (14 < 15, slot unchanged), a child killed at its budget leaves one `rc 124` line per hour (rate-limited by the BOX-level stamp `state/.dispatch-124-<child>-<event>.stamp`, beside `.notoken-*.stamp` / `.notconfigured.stamp` — never a per-session file, never swept) and the next child still runs | **33784** |
| `32_transport_retry` | the transport line + retry marker (C6, App. D + G; KB 1195): `stub_fail 1 502` is absorbed by curl's `--retry` (1 extra hit, no FAILED, no marker); `stub_fail 9 502` -> one `chunk FAILED (502) … retry#1 ev= sid=` line, <= 4 hits (`KB_FLUSH_CURL_RETRY=1`: 2 attempts x 2 chains), `.retry` = `<epoch> 1 502 <end>` (field 4 = the FAILED CHUNK'S END, offset + bytes, always `<= size` — never the file size), n=2 on the next failed drain, removed by a clean drain that reaches that end; a dropped connection (000) is on the transient set; 401 is one hit, no retry, no marker; 429 -> marker + the LONG back-off honoured by the next Stop (0 requests at once AND with the marker 1000 s old — open under the exponential 300 s, closed under the 3600 s bound), a 4000 s-old marker opens it; lost 202 then growth -> the first window is capped at the marker end so the re-cut is byte-identical (`duplicate:true`, `dup=1`), the new rows reassemble to exactly the appended bytes; a capped retry drain that FAILS again keeps the same end in the marker (not the grown size), so after a second growth the next retry still re-cuts `[P, E1)` byte-identically and the new rows still equal exactly the appended bytes; source pins: the served ingest curl carries `--max-time`/`--retry`/`--retry-delay 3`/`--retry-max-time`/`$KB_CURL_RETRY_ALL`, no `--connect-timeout` in flush/kb-mcp-call/brief/update.sh, no `--fail` | **33784**, **1195** |
| `27_backfill_sweep` | `kb-flush-backfill.sh` on **offset accounting** (C7): exactly the bytes past each session's checkpoint leave -- a seeded transcript sends only its tail, byte for byte, under its own session identity; a transcript with **no checkpoint that the hook's own rule would not send from 0** (undatable: no timestamp, or pre-stamp) is `unknown`, listed and never sent by a bare `--push` (`--push --include-unknown` is the explicit opt-in, the positive control; a post-stamp one is `ready` at 0 -- case 33); `flushed` sends nothing; the old `.backfill-done` ledger is **inert** (a ledger claiming a session done changes nothing and is never rewritten); dry run by default; a second `--push` is a no-op; the hook is fed `hook_event_name=Backfill` (log `ev=Backfill`, never SessionEnd); an unrecoverable cwd is `skipped` with its reason; `--limit`/`--project` work; a bad flag exits 1; no token in the output | **33783**, **33784** |
| `33_sweep_auto` | the sweep the timer / piggyback run (C7): `--auto` has **empty stdout** and the exit-code contract (0 ran, 2 tripwire / refused `--seed`, 3 sweep lock held -- silently); the **quiet window** (`pin_sweep_clock`) skips a `live` transcript and drains it once the clock moves, `.sweep-last` written with the pinned `ts=`, `.sweep.trigger` consumed; a **held session flock** is `busy` (nothing sent, no `NOT CAPTURED`, no stall increment, `busy=` counted); **the HOOK meeting a held lock on a `Backfill` firing** (a stand-in hook takes the flock, then runs the real hook) logs exactly one `flush <project> Backfill skipped (lock held) ev=Backfill sid=<sid8>` — the byte-for-byte token the sweep's verdict grep reads as `busy (the hook found the session lock held)` — while PreCompact under the same lock stays silent and SessionEnd keeps its deferred line (stage 3 A3); a fork of a drained sibling reads `branch` and only its own bytes leave; `KB_SWEEP_BUDGET_BYTES` / `KB_SWEEP_MAX_TRANSCRIPTS` defer the rest oldest-first; a `Backfill` event **holds the trailing partial line** and the checkpoint **survives** (`flush_event=Backfill`, no SessionEnd stamped or logged); six no-progress runs log exactly **one `STALLED`** line, the transcript backs off `KB_SWEEP_STALL_BACKOFF` and is retried after it; the **tripwire** (no line-2 lineage marker, or `rm -f "$OFFF"` present) prints one `BUG: hook lineage mismatch` line, exits 2, zero requests; `--seed` snaps DOWN to a line end (`seeded <sid8> offset=N (snapped from M)`, logged) and is refused past the size / under a held lock / under `--auto` / for an unknown sid; an **off-lattice seed costs exactly one new row** then `duplicate:true` (`dup == N - 1`); **the hook's own rule for no-checkpoint transcripts**: a post-stamp first record is `ready` at 0 and `--auto` drains it, a pre-stamp one is `unknown` and `--auto` never fires it even with `--include-unknown` (`.sweep-last` `unknown=`), `KB_FLUSH_BRANCH_SCAN=0` turns a `branch` row into what the hook would do without the scan; **fd hygiene**: the hook is not handed the sweep's flock fd 8 / index fd 3, so a detached drain that outlives the run cannot keep `.sweep.lock` held (`--status` says `free`, the next `--auto` is not locked out); the tripwire's **log copy is rate-limited** (one an hour, `state/.tripwire.stamp`) while its stdout line is per run; the **stall back-off gates `--auto` only** -- an explicit `--push` inside it fires the transcript and refreshes `.sweep-last` (`mode=push`); `--seed` with a missing operand is a clean usage error; `--projects` / `--timeout` are exercised | **33783**, **33784** |
| `37_install_timer` | install.sh (C9): the `.checkpoints-trusted-since` stamp is written once, in UTC, BEFORE any hook is copied and never overwritten; the `kb-flush-sweep` user timer is rendered AFTER `.setup-version`, byte-identical across runs, and gated (Windows, `KB_SWEEP_TIMER=0`, no `--auto` in the served backfill, missing / degraded / `enable`-failing `systemctl`) — every path completes the install and prints exactly ONE `sweep:` line; the timer carries `OnStartupSec=10min` + `OnActiveSec=10min` beside `OnBootSec=10min` (wave C.2 — a Linger=no user manager restarts at every login, where OnBootSec is past and OnUnitActiveSec has no base, so rm1's timer sat `elapsed`, NEXT n/a; with `Persistent=true` a past OnBootSec/OnStartupSec is a spent one-shot, so OnActiveSec — re-based on every start/restart, which install.sh issues when the units changed — re-arms a long-running manager's timer, review must-fix 6) | **33784**, **49064** |
| `38_rig_stub_plumbing` | the rig's OWN wave-C plumbing (C10), stub-only so a failure is a rig defect: dedupe keyed on `(session_uri, content_hash)` across projects (cross-project resend → `duplicate:true`, null id, four keys only, never names the canonical project) with the legacy `(kind, project, hash)` fallback for no/degenerate uri; the eight `flush_*` fields recorded verbatim, `flush_consistent` recorded and never a refusal, malformed stamps → 422 (fullmatch; a non-string `session_uri` is a 422, never a crashed handler); `POST /__fail` (N × code, `0` = dropped connection → curl `000`, hits recorded, dedupe key not consumed, MCP tool calls too, cleared by reset; a malformed knob body is a loud `stub_fail`/`stub_delay` failure); `POST /__delay` (`{}` restores the env default); fixtures carry a first-record timestamp (`RIG_FIXTURE_TS` for a pre-stamp one); `pin_sweep_clock`; `expose_flock` | **33783**, **34161** (rig fact) |
| `39_notify_brief_state` | notify-complete.sh / kb-session-brief.sh (C9): the `kb <flushed>/<size>` progress keeps its shape and gains ` synced`, ` retry#N`, `?/<size> unseeded` and (unhealthy only) what is wrong with the sweep, in plain words, from the per-session state files, silent while a run was asked for less than 35 minutes ago and after the hooks or the sweep were stopped on purpose; a CORRUPT offset beside `<okey>.unseeded` reads `?/<size> unseeded` (alone: omitted); the marker probe reads the single Appendix I spelling (`<okey>.retry`, never `<okey>.offset.retry`) (stage 3 A1/D); the brief prints a `[KB sweep]` line only when the sweep is stale/stalled/never ran, and its staleness scanner matches `sid=<sid8>` before falling back to the project. |
| `30_session_pin` | the session project pin (C4): the first git cwd RECORD pins the project once (`<slug>\t<how>` in `state/<okey>.project`, how = `gitfirst`/`kbproject`/`firing`), a tab-less cache line is a miss, `$HOME`/`/tmp`/non-git launches never auto-mint (against a reachable mint path, with a positive control), the pin drives token selection, `KB_FLUSH_PROJECT_PIN=0` derives per firing; a **CRLF** pin (`repeater\tkbproject\r\n`) ships `flush_project_by=kbproject` — never `kbproject\r`, which the REST schema 422s on every chunk (the LF pin is the control) | **33784**, **40411** |
| `40_minimal_path_dispatcher` *(image: `winsim`)* | the RAW Windows spawn PATH (wave C.1): `OSTYPE=msys` with the REAL `uname`, `HOME=/c/Users/rig`, exit-127 `grep`/`awk`/`perl`/`cygpath` and an MSYS-converted native `tr` first on the firing's PATH; a real `SessionEnd` through `kb-hook-dispatch.sh` with native `C:\…` transcript/cwd logs exactly one ` ok bytes=` verdict for the sid, writes the `winproj` pin, and the stub reassembles the transcript byte for byte; `SessionStart` on the same PATH prints the pre-brief body (not just the `[KB sweep]` line); none of the stand-ins but `cygpath` is ever reached | **40411** |
| `41_install_launcher` *(image: `winsim`)* | which `bash.exe` install.sh registers: Git's launcher `<root>\bin\bash.exe` when it exists (root from `cygpath -w /`, else `$EXEPATH`), for every event with the dispatcher still `args[0]`; without it today's `…\usr\bin\bash.exe`; a Linux box registers the POSIX dispatcher command | **40411**, **496** |
| `42_badpath_warn` *(image: `winsim`)* | a named transcript that resolves to no file logs ONE `BUG: transcript not found … ev=<event> sid=<sid8>` line to the literal `~/.claude/hooks/flush-session.log`, rate-limited per BOX (`state/.badpath.stamp`, 1 h — a re-fire or another sid adds nothing), exits 0 with empty stdout and creates no offset and no pin; an aged stamp logs again, an existing transcript logs no BUG line and submits; the fixture path sits OUTSIDE the projects root (a mis-converted path), because the session's own canonical `C:\…\.claude\projects\<slug>\<sid>.jsonl` with no state is a prompt-less SessionEnd since KB 51863 — a closing step pins that it logs case 48's `flush skip:` line and no BUG | **40411**, **51863** |
| `43_backfill_notoken_refused` | a rate-limited NEEDS TOKEN refusal (no hook line, a fresh `state/.notoken-<slug>.stamp` for the pinned slug) is the sweep verdict `refused` with `NEEDS TOKEN (rate-limited)` on its log line and in `state/<okey>.sweep` — never `no-progress`; an aged stamp (the hook logs NEEDS TOKEN itself) is the control; no token value anywhere | **40411** |
| `44_brief_names_stalled` | the SessionStart `[KB sweep]` line stays ONE ASCII line and names each session at/over the stall threshold as `<slug> (<sid8>) <verdict>`, adding `kb_setup(project="<slug>") prints one block to run here` only where the verdict is `refused` AND `.notoken-<slug>.stamp` exists (a transport stall beside a stale stamp gets no remedy); below-threshold sessions are not named; no `kbg_` value although a bait sits in the sourced `kb-tokens.env` | **40411** |
| `45_stale_copy_resume_elsewhere` | a session RESUMED from another directory (wave C.2): two `<sid>.jsonl` under `~/.claude/projects` share ONE `state/<sid>.offset`, and the live copy's flushes carry it past the frozen copy's size. The HOOK fired at the stale copy (SessionEnd, re-fired, then `Backfill`) exits 0, prints nothing, sends **0 requests**, leaves the checkpoint **byte-identical** and logs ONE `stale copy` line per 24 h labelled `stale-copy` (its tail is the live copy's bytes: `skipped`, no marker) or `stale-copy-diverged` (same size, different tail: `refused, nothing sent, no restart` and `state/<okey>.diverged` naming the copy, review must-fix 1) — never `restarting from 0`; the SWEEP's dry-run table lists both copies, the stale one `stale-copy` (a diverged one `diverged`) with a reason naming the covering copy and `no restart`, the live one `flushed` at the checkpoint / `ready` past it; `--auto` (quiet window satisfied) never fires a stale or diverged copy while the same run drains a live copy's own delta from the checkpoint (positive control); CONTROL, green before and after: a SINGLE transcript truncated below its checkpoint (mtime set explicitly NEWER than the checkpoint's) with no copy still logs `reason=shrank — restarting from 0`, re-sends from `flush_offset` 0, and a one-unterminated-line truncation puts the 0 on disk; `--seed <sid> current` with two copies seeds the LARGEST (the stale copy sorts first and is newer) and names it | **49064** |
| `46_stale_copy_refusals` | the wave C.2 review's refusals (must-fix 1, 2, and of must-fix 5 only the sweep's DISCOVERY-time tabling — the fire-time booking of a refused firing, silent or logged, is `tests/test_hook_stale_copy.py`'s), one shared verdict (`kb_shrink_verdict`, the `KB SESSION COPIES v1` block) in the hook and the sweep: **1. a GROWING/diverged copy** — copy A, a byte-prefix of the live copy resumed in the original dir (records appended, still behind the checkpoint, tail differs): SessionEnd + PreCompact exit 0, print nothing, send **0 requests**, leave the checkpoint byte-identical, never `restarting from 0`; `state/<okey>.diverged` names A (rewritten on EVERY firing — removed and re-written by the PreCompact) and ONE `reason=stale-copy-diverged … refused, nothing sent, no restart` line (24 h stamp); the dry-run row is `diverged` with REMAIN = A's whole size and a reason saying a `--seed` cannot settle it while a copy reaches the checkpoint and naming the remedy, `move this copy out of ~/.claude/projects` — never a `kb-flush-backfill.sh --seed` (review 2 must-fix 2), the summary says `1 diverged copy(ies)`; `--auto` fires nothing, `.sweep-last` `diverged=1 stale=0 unflushed=<A>`; notify says `kb ?/<size> diverged` for A **and** the live copy, never `synced`; `--seed <sid> <checkpoint>` keeps the checkpoint, removes marker + stamp and prints `cleared: state/<okey>.diverged (it named <A>)` (log: `cleared: diverged`) **and** `note: <A> is still behind the checkpoint and another copy reaches it -- the next sweep or firing marks it again; move it out …`; the next `--auto` re-marks it (`diverged=1`, the table still names the move, no seed); A moved out of `~/.claude/projects`, the next `--auto` clears the marker with ONE `backfill <sid8> … marker cleared: …` line, `diverged=0`, and notify for the live copy reads `kb <size> synced`. **2. LIVE COPY REMOVED / behind** — the frozen prefix copy left alone, its mtime set explicitly before the checkpoint's last write (relative to the offset file's own mtime; the offset is never touched): the hook refuses it (0 requests, checkpoint byte-identical, no restart, `state/<okey>.behind`, ONE `reason=behind` line naming `--seed <sid> current|<bytes>`); the dry-run rows are `behind` (REMAIN 0; the hook's marker, or `the file is frozen`), `2 behind the checkpoint`, a dry run writes no marker; `--auto` fires neither, `.sweep-last` `behind=2 unflushed=0`, and WRITES the marker for the row it tabled; RESUMED after the live copy is gone (appended, mtime now newer) both are still refused because the marker names the path (marker rewritten with the new size, `frozen=` KEPT at the size first marked; the sweep-marked one logs its first `… names this file` line naming the exact `--seed <sid> <frozen>`, never `current`; H's row REMAIN = resumed size − frozen). **3. CLEARING** — the frozen copy removed and the live one restored: the next hook firing logs ONE `marker cleared: state/<okey>.behind named <path>, which no longer exists` and removes marker + stamp (nothing sent); a dry run leaves a gone path's marker, the next `--auto` clears it (`backfill <sid8> <proj> marker cleared: …`); `--seed` (leg 1). **4. CONTROL** (green before and after): a single transcript rewritten smaller AFTER its checkpoint (mtime explicitly newer, no copy, no marker) tables `shrank`, restarts from `flush_offset` 0 byte for byte, writes no marker, and a one-unterminated-line rewrite lands the 0 on disk | **49064** |
| `47_marked_copy_any_size` | a copy a marker names is refused at ANY size (wave C.2 review 2, must-fix 1; the `frozen=` marker field, an additive owner amendment to D1): **1. behind, resumed below the checkpoint** — the live copy flushed and was removed, `--auto` marks the frozen copy A `size=F checkpoint=CP frozen=F`; A resumed (still < CP) + PreCompact: 0 requests, checkpoint byte-identical, the marker `size=<grown> … frozen=F`, ONE `reason=behind` line naming `--seed <sid> F` (`resumed since it was marked: its records past F were NOT sent`), never `current`; the row is `behind` with REMAIN = grown − F (never `current (its bytes were sent`), `--auto` fires nothing, `.sweep-last` `behind=1 unflushed=<grown − F>`. **2. grown PAST the checkpoint** — Stop (gate opened: `KB_FLUSH_STOP_MIN_BYTES=1`, `KB_FLUSH_STOP_MIN_INTERVAL=0`), PreCompact (silent inside the 24 h stamp: the marker's rewrite is its only trace) and SessionEnd each exit 0, print nothing, send **0 requests**, leave the checkpoint byte-identical and keep `frozen=F`; the lines (stamp aged 25 h) say `has grown to the checkpoint CP or past it … another copy's (draining from it would start mid-record) reason=behind — refused, nothing sent, no restart`; the row is `behind`, REMAIN = size − F; `--auto` (quiet window satisfied) fires nothing. **3. the exact seed** — `--seed <sid> F` prints `seeded <sid8> offset=F (snapped from F)` and clears the marker; the next SessionEnd sends exactly A[F:size] (first `flush_offset` F, byte F−1 a newline, bytes equal byte for byte), the checkpoint lands at A's size, the row reads `flushed`. **4. diverged, grown past the checkpoint while the live copy exists** — PreCompact and SessionEnd: 0 requests, checkpoint byte-identical, the marker still names A (no `cover=`, `frozen=` kept), the `has grown … reason=stale-copy-diverged — refused` line; the row is `diverged`, REMAIN = A's size, the reason names moving the copy out and offers no `--seed`; `--auto` fires nothing, `diverged=1 unflushed=<A>`. **5. CONNECTOR arm** — the hook marks the frozen copy behind (`frozen=F`); grown past the checkpoint, a PreCompact relays nothing, the checkpoint byte-identical, `frozen=F` kept. **6. released (review 3, must 1)** — a covered diverged copy A is marked, moved out of `~/.claude/projects` (the remedy) and the session resumed from A's directory: A's path holds the LIVE transcript plus new records, past CP. A dry run tables it `ready` (REMAIN = size − CP, no diverged count) and leaves the marker untouched; Stop (gate open) removes the marker and its stamp with ONE `marker cleared: state/<okey>.diverged named A, which now carries the checkpoint holder's prefix ev=Stop` line (a CONTENT check of [CP−4096, CP) against the copy that reaches CP, never an inode check) and sends ONE request from `flush_offset` CP, bytes exactly A[CP:size]; the checkpoint lands at A's size, the table reads A `flushed` and the old live copy `stale-copy` (red on 1ddef59: 14 checks, all in this leg) | **49064** |
| `48_promptless_session_end` | the SessionEnd of a session that never wrote a transcript (Claude Code writes `<sid>.jsonl` at the first recorded message; the VS Code config-cache probe and opened-and-closed panels end before one) logs ONE `flush skip: … ev=SessionEnd sid=<sid8>` line — no `BUG:` token, no box stamp, no offset, no pin, nothing sent — when the path is exactly `$HOME/.claude/projects/<one dir>/<sid>.jsonl` (also for a slug dir never created, a `HOME` with a trailing slash, and the real SessionStart → SessionEnd sequence through the dispatcher) and no firing of the session ever found its transcript (no `state/<sid>.*` — every firing past the file test leaves `<sid>.seen`, even a closed-gate Stop — and no `recall-<sid>.*`); BUG still fires for Stop, PreCompact, a `CLAUDE_CONFIG_DIR` root (the BACKFILL sweep never scans it), a path outside the root, one named for another sid, a nested one, a sibling root sharing the prefix, a session with state or a recall stamp, and a session whose closed-gate Stop found the transcript before it vanished; the pre-brief drops skip lines before its 40-line window (45 skips after uncleared BUG lines: it still warns — red against the old scanner); the daily STATE sweep retires an orphan `.seen` (no offset, transcript gone) only after 90 d and with a `no checkpoint: the session never drained` loss note, keeps a 45-d orphan, one whose transcript exists, and an aged `.seen` beside a fresh offset; an existing transcript drains with neither line | **51863** |
| `49_rest_probe_authenticated` | the REST reachability probe never sends a bearer-less request (2026-10-29: every `401 unauthorized ... GET /` kb-rest logged that day was this probe): a prompt's probe is ONE `GET /` carrying the project bearer (stdin config), then `POST /api/recall`; a slash command, a task notice or a reminder alone makes no request; `SessionStart` makes NO probe once its authenticated manifest fetch answered (manifest, then the recall) and with `KB_VERSION_CHECK=0` the authenticated probe is back (control); an unreachable base still logs ONE `RECALL UNAVAILABLE ... unreachable rc=7` line and trips the breaker on a prompt, and on a `SessionStart` whose manifest fetch failed; source pins: every curl statement at the REST base (continuation lines joined: manifest, probe, search) reads `-K -`, the MCP probe stays bare on purpose (a session-less request past the gate opens a stateful MCP session with no idle timeout); no token resolved: a `SessionStart` sends NOTHING (no bearer-less manifest fetch); an EMPTY-stdin prompt (the event named only as `$1` by the dispatcher) is gated at the prompt gates, never briefed as a session start | — |
| `50_mail_note` | a starting session is told about its session mail (owner decision 2026-12-18; `kb-mail.sh note` → `GET /api/mail/note`): on `startup` and `clear` once, before the pre-brief; on `resume`, `compact` and `fork` the note is ALL that is printed — no manifest, no search, no pre-brief (a compaction also sends `reset`, case 63); asked with the project's OWN token and at the name this session has used before; never in an unattended run (`CLAUDE_CODE_SESSION_ATTENDED=0`, or the entry point `sdk-cli` of a version without that variable), with `KB_MAIL_NOTE=0`, with only the shared token, or with a hot breaker; a login page, a cut answer and an empty one print nothing; a refused connection and a KB that takes the connection and stays silent exit 0 without a word, the latter after 4 to 9 s, or 7 to 11 s with two such addresses, and either way the KB is not asked again for 300 s (`state/.mail-note-down.stamp`, removed by the next answer); a `KB_MAIL_URL` from the environment is not used and gets no request, one from `kb-flush.env` is; a prompt never asks; `install.sh` puts `kb-mail.sh` beside the hooks and registers it for no event | — |
| `51_project_without_git` | without git the nearest `.kbproject`, in the folder or above it, names the project (`kb_declared_name`, `kb_declared_dir`), and the capture hook, the brief, the sweep's table and `kb-mail.sh` agree: the session is pinned to the declared name (`kbproject`) also when a later record is inside a repository, and from a folder below; a repository in such a folder keeps its own name (`gitfirst`), and never gets the tree's: not when git refuses to answer, not from a folder in it, and not for a folder that is gone (`firing`, the folder's own name), while a `.kbproject` of its own counts even then; one that is empty or has no letter or digit in its first line (blanks, `###`, non-Latin) is passed over, in a repository too; one in `$HOME` (also written with slashes behind it), `/tmp` or `$TMPDIR` (also reached through a link) names nothing | **97327** |
| `52_macos_bash` *(image: bash32)* | every script of the skill runs on the bash 3.2 that macOS ships: all of them parse (a `case` inside `<( … )` does not there, and a hook with a syntax error does nothing and tells nobody; the case first proves that the old bash rejects such a line and the rig's own does not); installed and fired by it through the dispatcher, a start (note and pre-brief), a resume (the note alone), a prompt (recall), a dialog (one push while it stays open, none after an answer), a `Stop` and a capture (offset at EOF, the declared project name) exit 0 with nothing on stderr; the sweep's table, `kb-mail.sh note` and `--help`, and `update.sh --dry-run` work | — |
| `53_rest_recall_boosts_project` | a KB from before `POST /api/recall` (404, and also 400, 405 and 422): the hook searches by itself over `GET /api/search` with `boost_project` = the session's project, k=3 for a prompt and k=5 for a start, and writes heading and lines itself; no other error leads to a second question | — |
| `60_recall_text_from_the_kb` | over REST the hook asks `POST /api/recall` once and prints the answer without its last line, byte for byte; what is sent: the event, the session, its project and up to 4,000 characters of the prompt, or the last commit subjects at a start; no part of it on a command line; an answer without a text prints and logs nothing; a repeated prompt can bring mail | — |
| `61_recall_answer_is_the_kbs` | an answer without the last line `@kb-recall` (a login page, a gateway, a text cut off) prints nothing, is logged once and trips the breaker, like an error of the KB; a refused token is logged and trips nothing | — |
| `62_recall_slow_kb` | a KB that takes the question and stays silent costs ONE prompt about 26 s: the hook gives up before its dispatcher kills it, logs that and trips the breaker, so the next prompt does not wait | — |
| `63_recall_after_compaction` | `SessionStart` with `source=compact` sends the event `reset`, prints nothing for it and searches nothing; none on a resume or a fork, over another transport, with `KB_PROMPT_RECALL=0`, with a hot breaker or to a KB that did not answer a moment ago | — |
| `64_recall_mail_name` | a prompt names the mailbox of its session as `.kb-mail-names` has it (`-` = the address without a name), so that the KB can say that there is mail; it names none without the project's own token, in an unattended run and with `KB_MAIL_NOTE=0`, and a start never does | — |
| `70_shared_settings_entry` *(image: `nojq`)* | the user's own hook in ONE settings.json entry with the KB's, in front of it, behind it and around it, also in the Windows `args` form: three installs with jq and three with python3 leave the user's commands and exactly one dispatcher per event, the same bytes from both tools | — |
| `71_settings_file_states` *(image: `nojq`)* | a settings.json that is empty or has a byte-order mark is filled in with nothing lost; one that is not one JSON object is left alone (exit 1, the line named, no script installed, the one-time code not sent); a private file behind a symlink keeps its mode and its link, with a copy as it was. Both JSON tools | — |
| `72_second_project_code` | a one-time code on a machine that is set up adds or replaces that project's line in kb-tokens.env and leaves kb-flush.env byte for byte; a code that is not used (spent, no network, LOCAL, CONNECTOR, another KB) ends with exit 3 and the reason, and is not even sent where the machine could not use the token; a person's token never takes the place of the machine's own one that works; KB_MACHINE; the warning about a replaced token | — |
| `73_update_tries_tokens` | update.sh with a dead shared token and dead lines in kb-tokens.env updates with the newest line that works and names the variable, never a value; four tries at most, the last one with the oldest name; a KB that is not reached is asked once | — |
| `74_turn_stamp_and_push` | the turn's stamp lies in `~/.claude/hooks/state/turns` (0700/0600) and a folder waiting in /tmp is not used; a push server that never answers ends inside the dispatcher's 11 s with a `push rc=28` line | — |
| `75_setup_on_old_bash` *(image: bash32)* | the parts of install.sh and update.sh that case 52 does not reach, on the bash of macOS: a shared entry behind a link, a second project's code, a spent one, dead tokens, a settings.json that is no JSON | — |
| `76_push_with_a_note` *(image: winsim)* | the push at the end of a turn says what came out and what Claude asks (owner 2026-12-25), written by a model of the KB, for which a Stop hook has no time: `notify-complete.sh` starts itself again, and that half outlives the process group of the hook, with `setsid`, with perl where there is none, with `nohup` on Git Bash; one push for one turn and one question to the KB, with the project's own key; switched off, with the hooks stopped, without setsid and perl, or without a KB the push says who has finished, and a KB that is away is asked again after five minutes | — |
| `80_sweep_once_per_interval` | a finished `--auto` run holds the hooks' next one back for `KB_SWEEP_INTERVAL`, with the REAL sweep behind a counter: the run deletes `.sweep.trigger`, the stamp that limits it, so every turn walked all transcripts again (case 31's stand-in never deletes it, case 33 pins the deletion alone); three closed Stops start ONE run, an old `.sweep-last` lets the next one start, and so does one from the future (a clock that was wrong once) | — |
| `81_pin_until_first_send` | the home folder's name (`how=firing`) is looked at again until something was sent (no offset file, or `state/<okey>.unsent`: every upload so far was refused with a 401): started in `$HOME` without a token for that name, then working in a repository that has one, the whole session files there from byte 0; after the first send the name never changes; the sweep finds the repository too and books its firing under the new name; any other folder without git keeps its own name, also with a repository inside it | — |
| `82_private_temp_files` | while a slow KB (`stub_delay 3000`) takes an upload, no file of the session in `/tmp` can be read by the group or by others, over REST and over MCP, and none is left afterwards (they hold raw text: scrubbing happens on the server) | — |
| `83_refusal_says_why` *(image: bash32)* | a refused upload logs the KB's own words in the `chunk FAILED (<code>: <reason>)` line, and the sweep repeats them; a refused token (401) is a `NEEDS TOKEN` line that names the token and the call to make, for the shared token and for the project's own one, shown by the next brief, also after a sweep whose own line is then the newest, without a token value; a machine that sends over MCP is told that the public address takes none; over MCP `kb-mcp-call.sh` reports `HTTP <status>` (000 = nobody answers). Over REST and MCP, on the rig's bash and on 3.2 | — |
| `84_fork_sends_its_own_text` *(image: bash32)* | a fork whose copied records name their original (`forkedFrom`, Claude Code since December 2026) sends what was said in it: `state/<okey>.offset` starts behind the last such record, one `branch of <original8>: seeded offset=` line says so, also for a fork of a fork that says nothing itself; when an older Claude Code copied a fork byte for byte the later of both seeds counts; words about the mark, and a record of another transcript inside a tool's result, are no mark; while the original's checkpoint does not reach the last copied message, or it has none, all is sent and the KB decides; in a conversation older than the trust stamp the sweep's table says `branch` and `--auto` sends what was said since, with the marker of the earlier refusal gone, and a fork whose own words are older than the stamp is refused as ever; `KB_FLUSH_BRANCH_SCAN=0` switches it off. The story is in `fork_story.sh`, on the rig's bash and on 3.2 | — |
| `85_fork_without_jq` *(image: nojq)* | the same with python3 as the only JSON tool | — |
| `86_stop_the_hooks` | the one line that every guide has for stopping the hooks is taken out of `SKILL.md` and run: after it none of the six events, no run of the sweep's timer and no update reaches the KB, nothing comes into a session, and the timer's unit ends with 0; once the file is back, the sweep sends the session from in between, but not one that `--seed <sid> current` kept out | — |
| `87_program_without_project` *(image: winsim)* | a conversation in which a program sent every prompt (`turnOrigin`, Claude Code since December 2026), in a folder without a repository, a `.kbproject` or a token, is `left-out`: one `flush skip:` line, no `NEEDS TOKEN`, nothing counted, a stalled record from before is over, and no new session is told about what was logged before; it is not fired again until it grew, the settings, the tokens or the hook are newer, its folder has become a project, a week has passed or `--push` asks, and then after all others; a person's word in it (a prompt, a message typed while Claude works, an answer in a dialog), a second copy of the session in another folder, a prompt without the mark, a repository (also one that it entered later), a `.kbproject` or a token, and it is sent or asked for as ever, a person's chat in the same folder too; a stalled session counts while something of it is left to send and nothing went out since: not once an event of its own sent it, `--seed` settled it or its transcript is gone, `--status` and a run for one project count the same, and after a new token it is tried at once, behind the new ones. The story is in `program_story.sh`, here with Windows paths | — |
| `88_program_other_shells` *(image: bash32)* | the same on Linux, on the rig's bash and on 3.2 | — |
| `90_signed_update` | a machine keeps its hooks current by itself: it learns the KB's key once, installs a signed release a week after it was made while a session starts (which does not wait), looks once in 20 hours, and tells the KB how it went (`hook_update`); a release signed by a stranger, a file altered on the way and scripts that do not run in the empty home folder (`kb-selftest.sh`) change nothing, and the next session says so once; an installation that was cut off is taken back; `KB_HOOK_AUTO_UPDATE=0` asks nothing, and the KB hears `off`. The rules themselves are in `tests/test_hook_update.py`, against the real server | — |
| `91_signed_update_winsim` *(image: winsim)* | the same with `OSTYPE=msys`, under which every script puts `/usr/bin` in front of its PATH, so that the stand-in `curl` of the self-test comes after the real one; with a `find`, a `sort` and an `ssh-keygen` of Windows first on the PATH, without `setsid` and `flock`, and with a `kb-flush.env` and a `kb-tokens.env` whose lines end in CR, which the flush and the recall read as well | — |
| `92_signed_update_bash32` *(image: bash32)* | the same on bash 3.2; a script that only a newer bash can read stays out | — |
| `93_signed_update_nojq` *(image: nojq)* | the same with python3 as the only JSON tool; without a working `ssh-keygen` the installed scripts stay, the session says why, and updates are made by hand | — |
| `94_signed_update_locked_down` *(image: nojson, `/tmp` mounted noexec)* | the same with the jq beside the hooks as the only JSON tool and a `/tmp` where no program may start: the self-test uses that jq and keeps its stand-ins in `~/.claude/kb-setup`, and never calls the machine's own `systemctl` | — |
| `wincases/05_real_flush_end_to_end` *(lane: Windows)* | the real-Git-Bash end-to-end flush with native `C:\…` paths (as before) **plus wave C on the real box**: a drained SessionEnd keeps the offset at the transcript size; a closed-gate Stop makes 0 requests and no log line (`KB_SWEEP_INTERVAL=0` keeps the piggyback sweep out of these bounds); an open-gate Stop's *parent* wall time is printed and asserted < 3 s (the dispatcher's Stop budget: no git, no mint, no rotation in the parent) while its child drains; the `nohup`-detached drain survives a 1 s `kb_timeout` killing its parent (rc 124); delta records carry a `timestamp` | **33784** |
| `wincases/08_real_large_post` *(lane: Windows)* | a >= 1,000,000-byte REST POST (the hook's plaintext fallback on a 999 KB incompressible transcript; the gzip path of the same bytes is ~0.94 MB and is sent too) through `stub_delay 12000` is answered **202** on real Git Bash/Schannel — one request, no retry of a request still in flight, offset at EOF; the served ingest curl carries no `--connect-timeout` | **1195** |

## Image variants

Some facts can only be pinned on a differently-equipped box: one with no `jq`, or
no `python3` either, or no `setsid`. A case declares that in its header:

```sh
# IMAGE: nojq
```

`run.sh` then builds `Dockerfile.<variant>` **FROM the base image**
(`--build-arg BASE=…`) and runs that case in `kb-hookrig:1-<variant>`. No header
line = the base image. An unknown variant aborts the run rather than silently
falling back. `--clean` removes the variants too. `# TMP: noexec` in a header mounts
`/tmp` so that no program can start there.

| variant | what it removes | why it cannot be faked in `$HOME` |
| --- | --- | --- |
| `nojq` | `jq` (keeps `python3`) | `command -v jq` must really find nothing |
| `nojson` | `jq` **and** `python3` | same, for both |
| `winsim` | `setsid` **and `flock`** (Git Bash has neither); adds a writable `/c` and `/d` | `util-linux` is Essential (un-removable via apt), `command -v flock` must really find nothing for the hooks' mkdir lock path (`<okey>.offset.lock.d/pid`, proposal_v2 App. B) to run, and a converted `C:\…` path must resolve to a real file. The build fails if either binary is still resolvable. |
| `bash32` | nothing; adds macOS's bash 3.2 as `/opt/bash32/bash`, on no `PATH` | the old parser is the point: only the real binary rejects what it rejects. It comes from Docker's official `bash:3.2` image, so the first build needs the network. The build fails if it is not 3.2. |

Each variant **moves** the tool to `/rigbin` instead of deleting it, and the
image sets `RIG_JQ`/`RIG_PY` to those paths: `/rigbin` is on no `PATH`, so the
harness can still build fixtures and assert while the code under test can find
nothing. `lib.sh` therefore uses `$RIG_JQ`/`$RIG_PY` and never a bare `jq`.
A case that deliberately re-exposes a tool (case 22 copying a jq next to the
hooks, case 23's `expose_setsid` positive control, case 36's `expose_flock`)
does it explicitly, in the case source.

## Known defect (XFAIL)

There is currently none: `12_incomplete_config_silence` was the last one and is
now a green regression gate (the hook logs `NOT CONFIGURED` and the pre-brief
surfaces it). The mechanism stays available — mark a case `# EXPECT: xfail` and
write the defect out in the header; when it starts passing the runner reports
`XPASS` (a failure) and you delete the marker, which is the moment the KB fact
gets corrected too.

## Adding a case

1. Create `cases/NN_name.sh`. The header comment must state **which fact it pins**
   and cite the `kb-system` item id when there is one, plus the source line in the
   skill (`flush-session-to-kb.sh:81-96`) or the repo (`src/kbcore/compress.py:21`).
   A case with no stated fact is a test; a case with one is knowledge.
2. `. /rig/lib.sh`, use `new_home <name>` for a clean-room `HOME`, one of the
   `cfg_*` writers for the transport, then `install_hooks`.
3. Fire events with `fire`/`fire_guarded` + `flush_event`/`prompt_event`/`start_event`.
   The flush hook **detaches**, so assert with `wait_stub`/`wait_log`, never with a
   bare `sleep`. For "nothing should happen", call `settle` twice and assert
   `stub_total` is 0.
4. Pair every negative assertion with a **positive control** in the same case. "No
   request was made" proves nothing unless the same setup without the suppressor
   does make one.
5. Run `bash tests/hookrig/run.sh NN` until green, then the whole suite.

If a new case fails because the **hook** is wrong, do not weaken the assertion.
Either fix the hook, or mark the case `# EXPECT: xfail` with the defect written
out in the header — and say so in the KB.

## The CONNECTOR lane (opt-in, NOT hermetic)

`tests/hookrig/run-connector.sh` is the one lane that cannot be stubbed: CONNECTOR
mode relays through a headless `claude -p` and the KB tool lives on the SERVER side
of the claude.ai account, so proving it works means real egress, real Claude usage,
and a real row in the LIVE ingest queue. It is therefore NOT part of `make hooktest`
and refuses to run without `KB_HOOKRIG_LIVE=1`.

    KB_HOOKRIG_LIVE=1 bash tests/hookrig/run-connector.sh

Containment: a disposable project (`kb-hookrig-live`), and the script DELETES the
queue rows it creates so the nightly drain can never mint knowledge from a test.
It also asserts afterwards that the project owns zero knowledge items.

Requirements: a `claude` binary (found the same way install.sh finds it) and
`~/.claude/.credentials.json`, both mounted read-only. It runs on the rig image —
the container is non-root, so packages must be baked in at build time, not apt-got
at runtime.

VERIFIED 2026-07-26: install selects CONNECTOR from a mounted binary alone; the
relay reaches the claude.ai KB connector and a real submission lands in the live
ingest queue (23,827 bytes); the offset advances (resume-not-resend); cleanup
leaves nothing behind.

RESOLVED 2026-07-27 — connector chunking is now pinned, hermetically. The open
question was whether the bytes beyond the first ~24 KB chunk relay at all: on a
57 KB transcript only the first chunk had landed inside the live lane's wait
window. The live lane could never settle it cheaply, because every chunk there is
a real `claude -p` costing real usage and tens of seconds.

`CLAUDE_BIN` is just a path to an executable (flush-session-to-kb.sh:498), so
cases 13 and 14 stand a RECORDER in place of the model (`fake_claude_relay` in
lib.sh) and assert the byte contract directly — free, deterministic, no egress.
Between them they pin: chunk sizing and line-boundary cutting, byte-for-byte
reassembly of the delta, offset advance per ACCEPTED chunk, the KB_CONNECTOR_MAX
per-firing budget, SessionEnd draining in full (it is terminal, so honouring the
budget would strand the tail forever), the partial-line hold and its SessionEnd
exception, every failure classification leaving the offset untouched so the
refused chunk is retried verbatim, and the truthful ok/partial/cap logging.

The answer to the original question: the remaining chunks DO relay, on the next
firing, exactly as KB_CONNECTOR_MAX intends. The live lane's empty log was the
detached relay still in flight when the container exited, not lost content.
run-connector.sh keeps its narrower job — proving the real relay reaches
claude.ai — and no longer has to carry the byte contract.

## The WINDOWS lane (opt-in, a REAL box over WinRM)

The container has a `winsim` variant, but it *simulates* Windows: a stubbed
`uname -s`, a shell-script `cygpath`, a hand-written `timeout.exe`. It pins the
logic and cannot falsify the platform assumptions underneath it.
`tests/hookrig/run-windows.sh` runs the **same skill and the same assertion
library** (`lib.sh`, via the thin `winlib.sh` shim) on an actual Windows box:

    make hooktest-win                       # all windows cases
    bash tests/hookrig/run-windows.sh 02    # only matching cases
    bash tests/hookrig/run-windows.sh --keep  # leave the remote sandbox for poking

Credentials come from the repo-root `.windows` (gitignored):
`WIN_IP` / `WIN_USER` / `WIN_PASSWORD`. They are never printed and never placed
on a remote command line. Needs `pywinrm` on the driving host (`apt install
python3-winrm`) and Git Bash at `C:\Program Files\Git\bin\bash.exe` on the target.

Containment, which matters because this is somebody's real machine:

* every case runs with `HOME` inside a per-run sandbox under the remote `%TEMP%`;
* the host's real `%USERPROFILE%\.claude` is hashed before and after — a change
  fails the run (the same tripwire the container lane gets for free);
* the stub runs on the Windows box's own **loopback**, so the hooks under test
  still talk to a hermetic KB. Only the control plane crosses the network;
* teardown tree-kills the stub and removes the sandbox, and startup sweeps
  sandboxes orphaned by a killed run (older than 6h, so it can never touch a
  concurrent one).

### What this lane caught that the simulation could not

* **The `timeout.exe` trap is only reproducible on a specific PATH.** Git Bash
  puts its own coreutils `/usr/bin/timeout` *ahead* of System32, so the default
  Git Bash PATH does not reproduce the trap at all — but Claude Code spawns hooks
  through CreateProcess with the system PATH, where System32 wins. Case 02 now
  forces a System32-first PATH and asserts against the genuine Microsoft binary
  (which really does answer `ERROR: Invalid syntax` instead of running the
  command). Testing only the default PATH would have declared this safe while
  shipping the exact configuration that breaks.
* **`kb_timeout` memoises its choice in a global**, so probing it inside `$(...)`
  discards the result and leaves any assertion about the chosen backend
  inspecting an empty variable. Cases must probe in the current shell.
* Project slugification is real and load-bearing on Windows: a cwd of
  `C:\...\My Project` submits as `my-project`, and spaces in paths are the norm
  there, not an edge case.

### Rig-side traps worth remembering

Three of these cost real debugging time and are designed around, not worked around:

* `Start-Process` **blocks forever** under WinRM; a detached background process
  needs `Win32_Process.Create`.
* A case's stdout must be redirected to a FILE inside the wrapper. If it were a
  PowerShell pipe, the hooks' detached `nohup` child would inherit the write
  handle and `Out-String` would hang long after the case exited.
* PowerShell's `-like` is a **wildcard** operator, not regex: `\\` there is two
  literal characters. A cleanup filter written with escaped backslashes silently
  matches nothing. Kill by PID — and with `taskkill /T`, because
  `Win32_Process.Create` hands back the `cmd.exe` wrapper, not the python child.

VERIFIED 2026-07-26 on Windows 11 Pro / Git Bash 5.2.26: 6 cases, 78 checks,
green; run concurrently with three container lanes with zero interference and
zero leaked resources on either side.
