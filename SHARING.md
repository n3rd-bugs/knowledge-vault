# SHARING.md — per-project sharing (operator guide)

How to give another person (or a script) access to *specific projects* in the
Knowledge Vault without handing over the master token. Introduced by migration
`011_principals.sql`; managed with the `kb principal` CLI on the host.

Hostnames below are placeholders — substitute your own deployment:

| Surface | Placeholder URL |
|---|---|
| Remote MCP (claude.ai connector) | `https://kb.example.com/mcp` |
| REST API | `https://api.example.com/api` |
| Web page | `https://kb.example.com` (shares the MCP address) |

## 1. The model in one minute

- **Owner** — not a database row. The master `KB_TOKEN` and any email on
  `KB_WEB_ALLOWED_EMAILS` resolve to the implicit owner principal with
  unrestricted read/write over everything. `KB_TOKEN` works only on the KB
  server itself: every surface refuses it on a request that came through the
  tunnel, so away from the server the owner signs in with Google.
- **Grantee** — a row in `principals` plus explicit rows in `principal_grants`.
  A grantee sees *only* the projects granted to it, everywhere (MCP tools, REST,
  web UI). Requests touching a non-granted project get the same `NotFound` a
  truly nonexistent target would — a grantee cannot even detect that other
  projects exist (the "no-oracle" wall in `kbcore.scope`).
- **Read-only by default.** A grant confers read access. A per-project `--rw`
  flag exists for the rare case a grantee should write to that one project
  (write implies read); leave it off unless you have a concrete reason.
- **Capability roles gate FEATURES; grants gate ROWS (they AND).** Each grantee
  has a `role` (`guest` < `reader` < `contributor` < `reviewer`) whose capability
  bundle decides which features it may use at all — search, browse, **save**,
  **review-resolve** — while grants keep deciding which projects it may touch.
  Default `reader` is today's read-only surface. `contributor` adds web/MCP
  **save** (ANDed with an `--rw` grant); `reviewer` adds listing and
  reject/dismiss of the review queue. Set with `kb principal create --role ...`
  or `kb principal role <name> <role>` (role change is CLI-only). The web UI is
  read-only for `guest`/`reader`; contributors/reviewers get the confined write
  surface below — but **trust escalation (promote) is always owner-only**.

### Web contributions (A11-3) and the pending-review lifecycle

A `contributor`/`reviewer` (or the owner) can write from the browser, but a
non-owner web write is **capability-gated, project-scoped, forced
`trust='unverified'`, and quarantined from retrieval until you promote it**:

- **Contribute** (`/save`, and the supersede/link forms on `/item/{id}`) — a save
  lands the item `status='pending'` + `unverified` with a `web_contribution`
  review row, in one transaction. It is **absent from every `kb_search`** (owner
  and grantee) until you promote — so a web contribution can never inject
  content into an agent session before you have seen it. A web *supersede* is a
  PROPOSAL: the original stays active until you promote the replacement.
- **Review** (`/review`, reviewer+) — reject archives an unverified item; dismiss
  closes the row untouched. Both need an `--rw` grant on the item's project.
  There is **no web promote** — promoting a contribution to `verified`/`active`
  stays CLI/MCP-only (`kb review promote <qid>`, owner). A reviewer's queue shows
  only its granted rows, with cross-project titles/ids scrubbed from the detail.

The web can never mint verified knowledge nor de-quarantine one; a stolen grantee
cookie can at most *propose* content that waits for your review.

## 2. Two credential kinds — which one, for what

Every grantee is one of two kinds (`principals.kind`):

| | `kind='google'` (email identity) | `kind='token'` (`kbg_` bearer) |
|---|---|---|
| What it is | A verified Google email bound to the grantee | A `kbg_`-prefixed secret (256-bit; only its SHA-256 is stored) |
| claude.ai remote connector | **Yes** — signs in via Google OAuth during the connector handshake | No — the public MCP address takes Google sign-in only |
| Web page (`kb.example.com`) | **Yes** — "Sign in with Google" | Yes — paste the `kbg_` token into the login form |
| REST API / local MCP / scripts | No (there is no bearer to send) | **Yes** — `Authorization: Bearer kbg_...` |

Rule of thumb: a **human** who will use claude.ai and/or the browser gets a
`google` grantee for their Gmail address. A **script, a CI job or the session hooks
of a machine** get a `token` grantee: it opens REST from anywhere, and MCP on the
server itself (from elsewhere through an SSH tunnel, [docs/COPILOT.md](docs/COPILOT.md)).
One person can hold both (two principals, same grants).

## 2.4 Per-project capture tokens

A machine that works across several projects should carry one **narrow,
revocable** credential per project rather than one broad credential for all of
them. It gets each one with a one-time code: `kb_setup(project="myproj")`, and run
the block on the machine (§2.5). What cannot run that block gets its token here, and
the token then stands in that conversation:

```
kb_project_token(project="myproj", machine="laptop")
  -> KB_TOKEN_MYPROJ=kbg_…      # add to ~/.claude/kb-tokens.env (chmod 600)
```

| Property | Behaviour |
| --- | --- |
| Scope | `contributor` role + exactly ONE read-write grant. It can search, browse and save in that project and **nothing anywhere else**, unless you put the project in a group (`KB_PROJECT_GROUPS`): then it also reads the other members, and if `kb-system` is one of them, what its sessions report about the KB's own files is filed there |
| Naming | `<project>@<machine>`, so `access_log` names the machine and revocation is per machine. The project is always spelled as the hooks spell it (`my_repo` → `my-repo`); another spelling is refused, because no hook could use the token. A machine's name over 41 characters becomes its beginning and a short hash |
| Revoke | `kb principal revoke myproj@laptop` — a timestamp flip; the next request stops |
| Re-issue | Issuing again for the same (project, machine) **revokes the previous token**, so a leaked one dies when you replace it. Only the owner can replace a live token, and is told when it was last used: it may be another machine's with the same host name (§2.5, `KB_MACHINE`). A machine can renew its own. Do not revoke first: a revoked name stays blocked until `kb principal restore` (§5) |
| New projects | An owner may take a token for a project that does not exist yet — that is how you start one |
| Never an escalation | You can only get a token for a project you can already write; it carries access, it never grants it |
| Proves its machine | A machine's own token cannot get a token for another machine, nor an enrolment code: session mail shows the machine name as proven ([docs/SESSION_MAIL.md](docs/SESSION_MAIL.md)) |
| Expiry | Opt-in (`expires_days`). Default none: a capture credential that expires unannounced is a silent outage — revocation is the answer, and it is immediate |

`kb_project_tokens()` lists live tokens (never secrets), including which have
expired — so a machine that stopped capturing can be diagnosed rather than
guessed at.

**The hook picks the right one automatically.** It already knows the project
(the slugified cwd), so it selects `KB_TOKEN_<PROJECT>` from
`~/.claude/kb-tokens.env`. If there is no token for that project it does not
fail obscurely — it writes a `NEEDS TOKEN` line naming the variable to add and
the exact call to make, and the next session's pre-brief puts it in front of
you. The shared `KB_TOKEN` is a fallback only on the KB server itself; another
machine that still uses it is refused (it came through the tunnel).

## 2.5 Enrolment codes

A machine sets itself up, and later gets the token of each further project, by
redeeming a **one-time code** (`kbe_…`) rather than by having a bearer pasted into it. `kb_setup`
prints this block with a code that works for about 15 minutes:

```bash
export KB_ENROL_CODE=kbe_…
export KB_REST_URL=https://api.<host>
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

A new machine needs all of the scripts; `GET /api/setup/manifest.json` has the list with their digests.

**Hooks from before signed updates never update themselves.** The morning message names each such
machine once, the nightly report every day. On one with old hooks and no
`~/.claude/kb-trust/allowed_signers`, run `bash ~/.claude/hooks/update.sh` once by hand. Look for
`updates:  by themselves`.

**After that the machine keeps the scripts up to date by itself.** The KB server signs every release
of them, and `install.sh` learns its public key, once, into `~/.claude/kb-trust/allowed_signers` (the
line `updates:` in its output says whether). A starting session looks for a new release once a day and
installs it when it is a week old, or at once when the owner marked it as stable. It takes only what
that key has signed, tries the scripts in an empty home folder first, and puts the old ones back if the
installation does not end well. If anything goes wrong, the next attended session says so once.
`~/.claude/kb-setup/update.log` has the details.

| In `~/.claude/kb-flush.env` | |
|---|---|
| `KB_HOOK_AUTO_UPDATE=0` | no updates by themselves; the pre-brief then says when the scripts are `OUT OF DATE` |
| `KB_HOOK_UPDATE_DAYS=14` | wait two weeks instead of one; `0` takes every release on the day it comes. The KB does not know this number: from the ninth day of a release its nightly report names the machine as out of date |

`~/.claude/hooks/update.sh` takes the newest release at once (`--dry-run` only gets and tries it). Any
live token of the machine will do: it tries `KB_TOKEN`, the newest lines of `kb-tokens.env` and the
oldest one, four at most. If the KB refuses all of them, delete the lines of dead tokens or run the block
of a new `kb_setup`. It checks signatures with `ssh-keygen` of OpenSSH 8.1 or newer (2019; Git for
Windows and macOS bring it). On a machine without that, or with a KB that signs nothing, it takes what
the KB serves, compared with the KB's own digests, and only when somebody runs it.

**"REFUSED an update"** means that a release was not signed with the key that this machine knows. If the
KB itself moved, or its owner made a new key, delete `~/.claude/kb-trust` and run `update.sh`: it learns
the new one. If you know of no such change, ask the owner of the KB before you do that.

**On a machine that is set up already** the same block is for one more project: it adds or
replaces that project's `KB_TOKEN_<PROJECT>` line in `~/.claude/kb-tokens.env` and nothing
else; `kb-flush.env` stays. It fetches no scripts there, because what a new machine fetches is not
signed. It waits up to a minute for a running update, then asks you to try again if it is still running.
The installer in `~/.claude/kb-setup` can repair `update.sh` itself. If the set is incomplete or the
other hooks differ, `update.sh` must bring the newest signed release first. A machine with older hooks gets the
current scripts, and the key with them. The code works where `kb-flush.env` names the same KB over
REST. In LOCAL, MCP or CONNECTOR mode it is not used. Whenever no token is added, the last lines of
the output say why, and the exit code is 3.

**A grantee's code** gives a token with that person's own access to all their projects, called
`<person>-<machine>`. A new machine uses it for every project; on one that is set up it goes into
the line of the project that it was asked for. It never replaces the machine's own token
(`<project>@<machine>`) while that one works, because session mail takes only that one.

**Two machines with one host name** (Git Bash and WSL on one PC, cloned VMs) must not share
one: the second would take over the first one's token, and with it its session mail. Run
`export KB_MACHINE=<name>` before the block on one of them. A new machine keeps the name in
`kb-flush.env` for its next code; on one that is set up already, add that line there yourself
(`KB_MACHINE=<name>`).

Why a code rather than the credential: `kb_setup` answers into a chat
transcript, and the session hooks flush transcripts **into the KB**, which is
then backed up off-site. A live bearer sent that way is durable in three places
at once. A code is single-use and short-lived, so after redemption the
transcript holds a dead string.

| Property | Behaviour |
| --- | --- |
| Authority | Never more than the identity that asked. Owner → a per-project token for the project the code names; grantee → a fresh per-machine `kbg_` with exactly their grants, and only for a project that they can write; ungranted identity → no code at all |
| Lifetime | ~15 min (clamped to 60), max 5 unredeemed per identity |
| Single use | One atomic `UPDATE … WHERE redeemed_at IS NULL`; two racing redemptions cannot both win. A code that is refused because of a name (the machine's, or one that was revoked) is not used up |
| At rest | SHA-256 only (`enrolment_codes.code_hash`); plaintext shown once |
| Refusals | Unknown / malformed / expired / already-used are **byte-identical** — no oracle |
| Authentication | A `kbe_` code authenticates as an identity with **no projects and no capabilities**, so `POST /api/enrol` needs no auth exemption and every other route sees a caller that can read and write nothing |
| Revocation | Expire the row, or let the TTL lapse; the nightly pass sweeps dead rows |

A code is a credential and is redacted on ingest like any other (`kbe_`/`kbg_`
both match the scrubber).

## 2.6 After install: checkpoints, seeding and the sweep

One checkpoint per session (`~/.claude/hooks/state/<session>.offset`) says how much of its transcript the KB
has. It is never deleted, and never edit one by hand: the server refuses a part that it already got whole, but
not one that is cut elsewhere.

A transcript from before the first installation of these hooks has no checkpoint, and an older hook may have sent
it already. So the hook does not send it (`unseeded` in the log, `kb ?/<size> unseeded` on the phone) until the
owner says how much of it the KB has. A checkpoint that cannot be read is treated the same way. The first command
prints the table per transcript; the second says that the KB has the session up to now, the third up to a byte
(snapped to a line end):

```bash
~/.claude/hooks/kb-flush-backfill.sh
~/.claude/hooks/kb-flush-backfill.sh --seed <sid> current
~/.claude/hooks/kb-flush-backfill.sh --seed <sid> <bytes>
```

A low seed sends again every part that went out in pieces after that byte. Take the
number from `kb queue coverage` (`--session <sid>`, on the KB server); `--seed` first
prints how far it moves the checkpoint.

The sweep (`kb-flush-backfill.sh --auto`) sends what sessions without an end left behind. Any hook starts it, at
most every 30 minutes, and on Linux also a timer of `systemd --user` that `install.sh` sets up (its line `sweep:`
says so; `loginctl enable-linger` keeps it going after you log out). `KB_SWEEP_INTERVAL=0` in `kb-flush.env` turns
it off, `KB_SWEEP_TIMER=0` only the timer; a timer that runs already goes on until the next installation or update,
or until `systemctl --user disable --now kb-flush-sweep.timer`. When the sweep does not work, the notice on the
phone and the start of the next session say so (`sweep:never`, `sweep:26h stale`, `sweep:STALLED n`, `[KB sweep]`).
In LOCAL mode, on the KB's own server, whole transcripts go into the queue, and there is nothing to sweep. The
details are in [REFERENCE.md](contrib/claude/kb-session-flush/REFERENCE.md) of the hooks.

To stop the hooks, move their settings away: `mv ~/.claude/kb-flush.env ~/.claude/kb-flush.env.off`. From then on
they send nothing and ask for nothing, in open sessions and by the timer too. Once the file is back, the text from
in between is sent. The KB's tools stay on: switch them off in `/mcp`.

**Windows (Git Bash)** has no such timer: what a killed session left behind waits until a hook runs again. If you
want one, add a task that runs the sweep every 30 minutes while you are logged on. Run this from Git Bash,
exactly as written:

```bash
MSYS_NO_PATHCONV=1 schtasks //Create //F //TN "KB Flush Sweep" //SC MINUTE //MO 30 //RL LIMITED \
  //TR "\"C:\Program Files\Git\usr\bin\bash.exe\" -l -c \"~/.claude/hooks/kb-flush-backfill.sh --auto\""
```

## 3. Sharing a project with a new person (owner steps)

Run these on the host, as the owner (the CLI uses the owner's `.env`).

### 3a. Human collaborator (Google identity)

```bash
# 1. Create the grantee bound to their Google email
kb principal create alice --email alice@gmail.com --note "Alice, acme collab"

# 2. Grant the project(s) — read-only unless you add --rw
kb principal grant alice acme-webapp
kb principal grant alice acme-infra

# 3. Verify (never prints secrets)
kb principal list
```

A share shows every active note of the project. A model took most of them from your sessions.
Verified means saved by the owner or a session using the owner's key, or later confirmed by the
owner (no proof a person read it). Unverified means nobody confirmed it.
The line of the session that such a note rests on is shown to you and to principals with the role
`reviewer`, not to a reader.

If your Google OAuth app is still in **Testing** status, also add
`alice@gmail.com` as a test user in the Google Cloud console — see §6.

Prefer point-and-click? The web admin (§3c) can create the same `google`
grantee — with its initial read-only shares and a ready-made invite email —
without touching the CLI.

### 3b. Script / machine (bearer token)

```bash
# --token is the default when no --email is given; shown here for clarity.
# Optional: --expires for a time-boxed credential.
kb principal create ci-reporter --token --expires 2026-12-31 --note "read-only CI"
kb principal grant ci-reporter acme-webapp
```

The command prints the `kbg_` token **once**. Only its hash is stored — copy it
now; it is not recoverable (use `kb principal rotate` if lost).

### 3c. Web admin

An **owner-only** web admin at `https://kb.example.com/admin` covers the
human-collaborator flow point-and-click. It lists every principal and their
project grants, and offers forms to grant a project (read-only) or revoke one.
It does not take from a machine the project that its sessions go to: they would
stay unsent, and this page could not give the right back
(`kb principal revoke <project>@<machine>` shuts a machine out).
Since the 2026-07-19 extension (Invariant 11 carve-out, Amendment A11-2) it can
also **create a `google` grantee**: one form takes the name (slug), their
Google email, an optional note, and a multi-select of projects — the principal
and its read-only initial shares land in a single submit (inputs are validated
server-side; unknown project values are silently skipped).

Each live google grantee then gets an **invite block** on its card: a
`mailto:` link plus copyable plain text with a personalized getting-started
guide (their project list, the connector URL, the web URL, what they can and
can't do, and that access is revocable). The server sends **no** email — the
link opens the owner's own mail client — and the text contains no secret by
construction (a google grantee has none). Grantees themselves get a read-only
`/welcome` page with the same steps, scoped to exactly their own grants.

Every grant made here is `rw=false`. **Token principals and principal
revoke / rotate / expiry remain CLI-only** — no secret ever transits a
browser. The admin surface is visible and reachable **only** to the owner — a
signed-in grantee gets a plain 404 (byte-identical to any unknown path, so the
page's existence is never revealed), and the mutating actions are
CSRF-protected. It is the sole mutating surface on the otherwise read-only web
UI (Invariant 11 carve-out, scoped strictly to owner-only share admin). The
`kb principal` CLI remains the full-power surface.

## 4. What the new person does

### Google grantee

- **claude.ai connector:** Settings → Connectors → *Add custom connector*,
  URL `https://kb.example.com/mcp`, and complete the Google sign-in with the
  granted email. The KB tools then appear scoped to their projects.
- **Web UI:** open `https://kb.example.com`, click *Sign in with Google*,
  choose the granted email. `https://kb.example.com/welcome` shows a
  personalized getting-started page (their identity + granted projects).

Signing in with a Google account that has no grants authenticates but resolves
to an empty-grant identity: no data is visible and nothing leaks.

### Token grantee

- **REST:** send the token as a bearer header:

  ```bash
  curl -H "Authorization: Bearer kbg_XXXX..." \
       "https://api.example.com/api/search?q=deploy"
  ```

- **Local MCP / Claude Code:** configure the KB MCP server with the `kbg_`
  token in place of the master token (same `Authorization: Bearer` header).
- **Web UI (fallback):** the login form also accepts a pasted `kbg_` token.

## 5. Revocation, rotation, un-granting

```bash
kb principal revoke alice          # kill the credential entirely
kb principal restore alice         # let a revoked one in again
kb principal rotate ci-reporter    # new kbg_ secret; old one dies immediately
kb principal ungrant alice acme-infra   # remove one project, keep the rest
```

- **`revoke`** flips `revoked_at` (never a row delete). The credential stops
  authenticating on the next request — **immediately** for web sessions and
  Google OAuth (both are re-resolved against the DB per request; a still-valid
  cookie dies at once), and **within the token cache TTL** for `kbg_` bearers
  (`KB_PRINCIPAL_CACHE_TTL`, default 60 s — only successful resolutions are
  cached). Revocation also flushes the cache in the process that ran it.
- **`restore`** lets a revoked grantee in again, with the grants it had, and shows
  them. A `token` grantee gets a new secret, printed once: the old one may be why
  it was revoked. A `google` grantee signs in as before, and sign-ins from before
  the revocation work again: a browser until 12 hours after its sign-in, the KB
  connector in Claude for up to a year. After a theft the person first removes the
  KB from the Google account (its list of connected apps), and you wait 12 hours.
  An end date that has passed is dropped, and the command says so; `--expires` sets
  a new one. For a grantee that is not revoked, `revoke` it first. Reads of a machine
  that no project group explains any more are named, with the command that takes
  them away. Nothing else uses a revoked name again: set-up on that machine is
  refused and says so.
- **`rotate`** mints a new secret for a `token` grantee and prints it once; the
  old hash is overwritten so the old token dies immediately. Grants, name, and
  audit history are preserved (same row). Rejected for `google` grantees
  (nothing to rotate) and for revoked ones (`restore` does it).
- **`ungrant`** removes a single project grant; the de-scoped project stops
  being readable on the next request (grant changes flush the token cache
  too). Re-running `grant` is an idempotent upsert — it updates the `--rw`
  flag rather than duplicating.
- **`--expires`** on `create` and `restore` sets a `TIMESTAMPTZ` after which the credential
  simply stops authenticating — good for time-boxed access with no follow-up.

## 6. Security notes

- **Confined web writes (A11-3).** The web's only knowledge-write module is
  `kbweb.views_write`, importing exactly five composed kbcore chokepoints
  (save-for-review, supersede-for-review, link, reject, dismiss) — never raw
  ingest/supersede, never promote (a mechanical allowlist test enforces this).
  A non-owner web write is forced `unverified` + quarantined until you promote,
  so the browser can never mint verified knowledge nor reach an agent's search
  before review. `guest`/`reader` grantees remain fully read-only.
- **No-oracle guarantee.** A grantee probing a withheld project gets responses
  byte-identical to a nonexistent one — no revoked-vs-unknown, no
  granted-vs-hidden distinction, on any surface. Unknown and revoked bearer
  tokens get the same 401.
- **Master key stays with the owner — for SHARING.** No act of sharing hands out
  `KB_TOKEN`: a grantee always gets their own `kbg_` token. Secrets are never
  stored (token hash only) and never printed by `kb principal list`; the
  plaintext appears exactly once, at create/rotate.

  **This now holds for enrolment too.** An owner's enrolment code briefly did
  hand over `KB_TOKEN`, because a fixed-grant credential cannot write a project
  that does not exist yet. [Per-project tokens](#24-per-project-capture-tokens)
  removed that reason: an owner code names the project the machine will capture
  and redeems to a narrow, revocable token for exactly it; each further project
  takes another code. No enrolled machine holds owner authority, and any one of
  them can be revoked on its own.
- **Audit.** Grantee reads are attributed by name in `access_log.principal`
  (NULL = owner/legacy).
- **One manual step that is NOT code:** the Google OAuth app must be
  **published out of Testing status** in the Google Cloud console. While the
  app is in Testing, (a) every grantee's Google account must be manually added
  to the test-user list before sign-in works, and (b) Google expires
  refresh tokens for Testing-status apps after about 7 days — so claude.ai
  connector sessions for added users silently die weekly until the app is
  published to Production.
- **Kill switch.** Stopping the tunnel container removes all public exposure
  at once, grantees included, with zero data change.

## 7. Quick reference

```
kb principal create <name> [--email <addr> | --token] [--expires <iso>] [--note <text>]
kb principal grant   <name> <project> [--rw]
kb principal ungrant <name> <project>
kb principal revoke  <name>
kb principal restore <name> [--expires <iso>]
kb principal rotate  <name>
kb principal list
```
