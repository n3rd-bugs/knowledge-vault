---
name: kb-session-flush
description: Set up, check, stop or repair the Claude Code hooks that connect a machine's sessions to the Knowledge Vault (KB) - they send the text of each session to the KB and bring notes from it into new sessions and prompts. Use when the user wants sessions saved to the KB, KB knowledge at the start of a session, these hooks on another machine or for one more project, or asks about a message of the hooks such as NEEDS TOKEN, NOT CONFIGURED, unseeded, OUT OF DATE or REFUSED an update.
---

# The KB session hooks

`install.sh` registers one script, `kb-hook-dispatch.sh`, for six events of Claude Code. It calls the others:

| Event | What happens |
|---|---|
| `PreCompact`, `SessionEnd`, `Stop` | `flush-session-to-kb.sh` sends the new text of the session, with the output of tools: before a compaction, at the end, and after a reply once 4 MB are new or 64 KB have waited for half an hour |
| `SessionStart` | `kb-session-brief.sh` brings notes that fit the repository's latest commits (not after a resume or a compaction: `KB_BRIEF_ON_RESUME=1`), and a note about session mail (off: `KB_MAIL_NOTE=0`). It also starts the updates (off: `KB_HOOK_AUTO_UPDATE=0`) |
| `UserPromptSubmit` | the same script brings notes that fit the prompt (off: `KB_PROMPT_RECALL=0`) |
| `Stop` | `notify-complete.sh` says on the phone that Claude has finished, if `~/.claude/notify.env` names a channel. Where the KB writes such notes, also what came out and what Claude asks (off: `KB_TURN_NOTE=0` in that file) |
| `PreToolUse`, only for a question to click on or a plan to approve | the same script says on the phone that Claude waits, if nobody has answered after three minutes (`NTFY_DIALOG_MINUTES` in that file; 0 = never) |

Every 30 minutes a sweep (`kb-flush-backfill.sh --auto`) sends what killed sessions left behind. The switches
stand in `~/.claude/kb-flush.env`. The hooks work in the background and never stop a session or a prompt. What
went wrong is in `~/.claude/hooks/flush-session.log`, and the next session is told.

## Set up a machine

1. Call the KB tool `kb_setup(project="<the repo's name>")`, connected as the KB's owner or as
   somebody who may write to the project. (The KB host has the repo and `uv` and needs no code:
   run `bash "<this skill dir>/install.sh"` there and go on with step 3.)
2. Run the block from the reply on that machine, within 15 minutes. It fetches the scripts, runs
   `install.sh`, and trades its one-time code for the machine's own token. Never ask for a token
   or paste one: a chat keeps what is in it, while a used code is worth nothing.
3. Read the `config:` line: `REMOTE via https://…` on a new machine, `kept existing …` on one that
   was set up before, `LOCAL enqueue via …` on the KB host. Exit code 3 means that no token was
   added; the last lines say why.
4. Run the smoke test that the installer prints and look in `~/.claude/hooks/flush-session.log`
   for `flush <proj> ok bytes=…` (REMOTE **and** MCP: one branch), `local <proj> ok bytes=…` or
   `connector <proj> ok bytes=…`. `partial` means that the rest follows with the next firing.

- **One more project on a machine that is set up:** the same steps. The block then adds that
  project's line to `~/.claude/kb-tokens.env` and leaves everything else as it is. New scripts come
  with it only when the machine does not know the KB's key yet (see "Updates"), or when the scripts
  in `~/.claude/kb-setup` are not the installed ones: then the newest signed release.
- **The project's name** is spelled as the hooks spell it: `my_repo` files under `my-repo`.
- **Two machines with one host name** (Git Bash and WSL on one PC, cloned VMs): run
  `export KB_MACHINE=<name>` before the block. Otherwise the second one takes over the first
  one's token; the installer warns when a live token was replaced.
- **`install.sh` without a code** takes the first way that fits: LOCAL, MCP, CONNECTOR, REMOTE. With
  a `claude` binary that is CONNECTOR, not REMOTE: each 24 KB costs a Claude call, and of more than 2 MB at
  once only the last 2 MB are sent. It never changes a `kb-flush.env` that exists: to change the
  mode, move that file away and run the block or the installer again. That changes the whole
  machine: CONNECTOR needs no token, but after a change to REMOTE every other project here needs
  a code of its own.

## Is it working?

| In the log, or told at the start of a session | What it means, and what to do |
|---|---|
| `flush … ok`, `local … ok`, `connector … ok` | Everything is sent |
| `partial … — will resume` | The rest goes with the next event |
| `NEEDS TOKEN` | Call `kb_setup(project="<that project>")` and run its block here |
| `NOT CONFIGURED` | There is no way to send, or neither `jq` nor `python3`. The line says which; no sudo is needed |
| `chunk FAILED (<code>: …)` | The KB's own words; `(000)` means not reached. It is sent again by itself |
| `unseeded` | A session from before these hooks, or a checkpoint that cannot be read. Nothing is sent until the owner says how far the KB has it: `--seed`, below |
| `diverged`, `behind`, `stale copy` | One session with two transcripts, see REFERENCE.md |
| `[KB sweep] …` | The line names the step to take |
| `OUT OF DATE`, `REFUSED an update`, an update that failed | See "Updates" |

The first command prints the table of what is sent and what is not, the second sends what is not. The other two
are for the owner to say that the KB has all of a session, or has it up to a byte:

```bash
~/.claude/hooks/kb-flush-backfill.sh
~/.claude/hooks/kb-flush-backfill.sh --push
~/.claude/hooks/kb-flush-backfill.sh --seed <sid> current
~/.claude/hooks/kb-flush-backfill.sh --seed <sid> <bytes>
```

Never delete or edit a file in `~/.claude/hooks/state/`: it holds how far each session was sent.

To stop the hooks, move their settings away: `mv ~/.claude/kb-flush.env ~/.claude/kb-flush.env.off`. From then on
they send nothing and ask for nothing, in open sessions and by the timer too. Once the file is back, the text from
in between is sent. The KB's tools stay on: switch them off in `/mcp`.

## Which project a session files under

The git root's directory name, slugified, or the first line of a `.kbproject` file at
the git root. Without git, the nearest `.kbproject` in the folder or above it names the
project (`kb_declared_dir`), and with none the folder's own name does. Ignored are one in
`$HOME`, `/tmp` or `$TMPDIR` itself or at the top of a Windows drive, and one without a
letter or digit in its first line. Where git cannot answer (not installed, or the
repository belongs to somebody else), nothing above the `.git` counts. The capture hook,
the pre-brief, the sweep and `kb-mail.sh` all use this rule.

Put a `.kbproject` into a folder of loose files that has repositories inside: without it,
a session there files under whichever repository its first commands touch (KB 97327). The
machine needs a token for the project that the file names, like for any other.

The sweep leaves out a conversation that a program held (`claude -p`: a judge that a session sent for, a script) in
a folder that is no project, if there is no token for it: it stays on the machine, and nobody is asked for one. The
table shows it as `left-out`, with the call that would change that. With one word of a person in it a token is asked
for as ever.

## Updates

They keep themselves current. Each starting session runs `update.sh --auto` in the background; it
looks once in 20 hours for a release that the KB server has signed and that is a week old (or marked
as stable), and installs it:

1. The signature is checked with the public key that `install.sh` learned once
   (`~/.claude/kb-trust/allowed_signers`), then the sha256 of each script. Nothing else is taken from
   the KB in an update, and nothing older than the installed release (`~/.claude/hooks/.setup-release`)
   or than the newest one that was ever here (`~/.claude/kb-trust/newest`).
2. The new scripts run in an empty home folder, against an address where nobody answers
   (`kb-selftest.sh`; by hand: `bash ~/.claude/kb-setup/kb-selftest.sh`). If they fail, they are tried
   once more the next day, because the disk may just have been full. After that the release is left alone.
3. The installed ones are kept in `~/.claude/kb-setup/previous` until `install.sh` has put the new
   ones in place and compared them. If that fails or is cut off, they are put back. A release whose
   installation failed is not installed again.

What happened stands in `~/.claude/hooks/state/.update` (`result=ok|failed|refused|no-signer`) and in
`~/.claude/kb-setup/update.log`. The next session tells a failure once, and each flush reports the word
to the KB, so the owner sees the machine in the morning push.

`bash ~/.claude/hooks/update.sh` takes the newest release at once (`--dry-run` gets and tries it, and
installs nothing). `KB_HOOK_AUTO_UPDATE=0` turns the automatic part off; then the pre-brief compares
`.setup-version` with the KB's `/api/setup/manifest.json` and prints an `OUT OF DATE` banner when they
differ. `KB_HOOK_UPDATE_DAYS` changes the week. A machine without the key (a KB that signs nothing, or an
`ssh-keygen` older than OpenSSH 8.1) is updated by hand in the same way, checked against the KB's
manifest only.

**`REFUSED an update`** means that a release was not signed with the key that this machine knows. If the KB moved
or its owner made a new key, delete `~/.claude/kb-trust` and run `update.sh`: it learns the new one. If nobody
knows of such a change, ask the owner of the KB first.

Any live token will do. It tries four at most, `KB_TOKEN`, the newest lines of `kb-tokens.env` and the
oldest one, and names the one that the KB accepted. If the KB refuses all of them, the next session says
so: delete the lines of dead tokens, or get a new token with `kb_setup`.

## More

[REFERENCE.md](REFERENCE.md) has the rules of the checkpoints and of the sweep, every state file, the four ways to
send, the limits, and what is special on Windows and macOS. Read it when a line in the log is not explained here,
and before you change a script.
