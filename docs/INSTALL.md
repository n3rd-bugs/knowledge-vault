# Setting up a new server

This gives one machine its own Knowledge Vault: database, MCP server, REST API and web page. At first
nothing is reachable from outside the machine. Steps 1 to 5 are the core; 6 to 8 are optional. Step 9 is for the
day you need a backup.

## What you need

- Linux with systemd, Docker with Compose 2.24 or newer, `git`, `make`, `zstd`, `ssh-keygen`, and
  [uv](https://docs.astral.sh/uv/). Python comes with uv.
- [Ollama](https://ollama.com). With the settings below the models take about 11 GB of disk.
- A graphics card for the nightly pass, which reads whole sessions with a language model. The numbers in this
  repository were measured on a 16 GB card. On a smaller card choose a smaller `KB_EXTRACT_MODEL`. Without a
  card, saving and searching work, but leave the nightly pass off (step 5).

## 1. The code

The services expect the repository at `~/kb/repo`, so link it there:

```bash
git clone <this repository> ~/knowledge-vault
mkdir -p ~/kb/{raw,inbox,backups,state,webconf,cache,hook-releases}
ln -s ~/knowledge-vault ~/kb/repo
cd ~/kb/repo
uv sync
```

Create the folders **before** the first start. Docker would otherwise create them as root, and the services
could not write there.

## 2. Settings

```bash
cp .env.example .env && chmod 600 .env
sed -i "s|^KB_DB_PASSWORD=.*|KB_DB_PASSWORD=$(openssl rand -hex 24)|;
        s|^KB_TOKEN=.*|KB_TOKEN=$(openssl rand -hex 32)|;
        s|^KB_UID=.*|KB_UID=$(id -u)|;
        s|^KB_GID=.*|KB_GID=$(id -g)|" .env
cat >> .env <<'EOF'
KB_PUBLIC_URL=http://127.0.0.1:8321
KB_PUBLIC_REST_URL=http://127.0.0.1:8322
KB_WEB_PUBLIC_URL=http://127.0.0.1:8323
EOF
echo "KB_WEB_SIGNING_SECRET=$(openssl rand -hex 32)" >> .env
```

The three addresses are what the vault gives to people and programs. They change with step 6.
`KB_WEB_SIGNING_SECRET` signs the sign-in cookies of the web page; without it, everybody signs in again after
each restart.

`KB_TOKEN` is the master key: it opens everything, and it works only on this server (every surface refuses it on
a request that came through the tunnel). Give every other machine or program a token of its own (step 4). If somebody
else may have a copy of it, replace it: put a new value into `.env`, run `docker compose up -d` and
`systemctl --user restart kb-worker.service`, and give the new one to the programs on this server that use it. Every
session on the web page ends with it. The database password is fixed at the first start; changing it in `.env` later
does not change it in the database.

A new secret goes into `.env` the way the block above does it, without being printed, and the containers are
started again at once. What a Claude session prints is stored in the vault, and a bare value is hidden there only
when the running services know it.

## 3. Ollama

Ollama stays on `127.0.0.1`: it has no password. The containers reach it through `kb-ollama-bridge`, which
step 5 installs. It forwards Docker's bridge address (`ip addr show docker0`) to Ollama and accepts only
container addresses. It needs `socat`.

```bash
sudo apt install socat
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/kb.conf >/dev/null <<'EOF'
[Service]
Environment="OLLAMA_MAX_LOADED_MODELS=1"
Environment="OLLAMA_NUM_PARALLEL=1"
EOF
sudo systemctl daemon-reload && sudo systemctl restart ollama

ollama pull qwen3-embedding:0.6b     # KB_EMBED_MODEL
ollama pull qwen3:14b                # KB_EXTRACT_MODEL
```

If the machine has a firewall, it must allow connections from Docker's networks to port 11434.
[deploy/system/ollama.service.d/override.conf](../deploy/system/ollama.service.d/override.conf) explains the
other two settings.

## 4. Start and check

```bash
docker compose up -d --wait db    # the database alone
make migrate                      # creates the tables
make up                           # builds the image and starts the services

uv run kb add --project scratch --title "First note" --body "The vault works."
uv run kb search "does the vault work"
KB_TOKEN=$(sed -n 's/^KB_TOKEN=//p' .env)
curl -s -K - http://127.0.0.1:8322/api/stats <<<"header = \"Authorization: Bearer $KB_TOKEN\""
```

| What | Address |
|---|---|
| MCP | `http://127.0.0.1:8321/mcp` |
| REST | `http://127.0.0.1:8322/api` |
| Web page | `http://127.0.0.1:8323`, sign in with `KB_TOKEN` |

From another computer, reach the web page with `ssh -L 8323:127.0.0.1:8323 <server>`.

A token for one program, here with the right to save in one project:

```bash
uv run kb principal create copilot --token --role contributor
uv run kb principal grant copilot scratch --rw
```

The token is shown once. [COPILOT.md](COPILOT.md) uses it for GitHub Copilot, [README.md](../README.md) §1 for
Claude Code, and [SHARING.md](../SHARING.md) covers the rest.

## 5. The background services

```bash
bash scripts/install_systemd.sh
```

This installs and starts the watcher for `~/kb/inbox`, a backup at 00:30, the nightly pass at 00:45, and a reminder for
the triage twice a month (below). On weekdays `KB_DRAIN_DEADLINE` stops the pass at noon; at the weekend it reads until
the queue is empty, at the latest until Sunday 14:00 (`KB_DRAIN_WEEKEND_TAIL_HOURS`: 10 hours before Monday begins).
The start times are in `systemd/*.timer`.
Without a graphics card, switch the nightly pass off again:

```bash
systemctl --user disable --now kb-consolidate.timer kb-consolidate-boot.timer
```

The containers can reach Ollama from now on. Ask one of them:

```bash
curl -si -K - "http://127.0.0.1:8322/api/search?q=does+the+vault+work" <<<"header = \"Authorization: Bearer $KB_TOKEN\""
```

The first note comes back. A line `X-KB-Search-Note: meaning search is down` means that the container cannot
reach Ollama: look at `systemctl --user status kb-ollama-bridge`, and at the firewall.

**Claude Code on this server.** Connect it as in [README.md](../README.md) §1. Then install the session hooks, or
the vault holds only what somebody saves by hand:

```bash
bash contrib/claude/kb-session-flush/install.sh    # says: config: LOCAL enqueue via …
```

From then on every session's text goes into the queue, the nightly pass takes notes from it, and new sessions and
prompts bring them back. [DATA_FLOW.md](DATA_FLOW.md) §1 says exactly what is sent, and
[SKILL.md](../contrib/claude/kb-session-flush/SKILL.md) how to see that it works.

**"Do the triage" (optional).** The notes that your sessions see most wait for you, because the nightly pass leaves
alone what somebody read lately. With this skill you say "do the triage" in Claude Code on this server whenever you
have tokens left. A cheaper Claude model then works through all of them in batches: it keeps a note or takes it out,
and says which of two conflicting notes holds. You are asked once at the end, and each batch can be taken back ([PLAN.md](../PLAN.md) §7.4). On the 1st and the 15th
the server reminds your phone, if at least 200 notes wait and the last triage is ten days old. It uses the channel of
the morning push (`KB_NOTIFY_URL` and `KB_NOTIFY_TOPIC` in `.env`), and
`systemctl --user disable --now kb-triage-reminder.timer` switches it off. Link the skill once, and it follows every update. Sessions that you open afterwards know it:

```bash
mkdir -p ~/.claude/skills ~/.claude/agents
ln -sfn ~/kb/repo/contrib/claude/kb-triage ~/.claude/skills/kb-triage
ln -sfn ~/kb/repo/contrib/claude/kb-triage/kb-judge.md ~/.claude/agents/kb-judge.md
```

Claude Code asks before it runs a command, and before it touches files outside the folder that you work in. To do
without these questions, add four lines to `permissions.allow` in `~/.claude/settings.json`. The skill itself still
shows you what it would do, and waits for your yes. For a single note that your yes confirms or takes out, Claude Code
still asks, on purpose:

```json
"Bash(uv run --directory ~/kb/repo kb review batch *)",
"Bash(uv run --directory ~/kb/repo kb review verdicts *)",
"Read(~/kb/state/triage/**)",
"Edit(~/kb/state/triage/**)"
```

Codex can do the same. What it reads goes to OpenAI, so it gets notes only of the projects that you name in `.env`, for
example `KB_REVIEW_CODEX_PROJECTS=acme,globex`, or `*` for all of them:

```bash
mkdir -p ~/.codex/skills
ln -sfn ~/kb/repo/contrib/codex/kb-triage ~/.codex/skills/kb-triage
```

Backups are in `~/kb/backups`, on the same disk. For a copy elsewhere, see `KB_OFFSITE_ENABLED` and
`KB_ARCHIVE_DIR` in `.env.example`; for an encrypted copy of the settings files and sign-in stores, set
`KB_SECRETS_RECIPIENT` there to the public half of an age key kept off this box. A skipped or incomplete settings
copy raises a `KB ALERT` in the morning. Step 9 says how to restore.

Nothing deletes knowledge, so a backup with fewer rows or originals than the last one is not trusted. It is kept as
`*.suspect`, the good copies stay, and the unit fails. So does every later backup, until you know the reason and run
`bash scripts/backup.sh --accept-fewer` once.

A backup is proven only when it has been restored. `make restore-test` does that in a throwaway container. To run it
every month: `systemctl --user enable --now kb-restore-test.timer`. Until it has run, the morning push raises
an alert once a week.

That proves the copies on this disk. The ones on Drive open only with your recovery key, so prove them yourself, with
the packages of step 8. In PowerShell on the computer that has the key, or without the first half in a terminal on the
server, where the script asks for the key and shows nothing:

```powershell
Get-Content kb-backup-recovery-key.txt | ssh SERVER kb/repo/scripts/offsite_proof.sh
```

It makes a vault from the three files on Drive alone, asks it, and deletes everything. That needs twelve times the size
of the dump as free disk space. `scripts/offsite_proof.sh --fetch`, up to a day before, does the download without the
key; `--clean` takes it away again. The key is in memory only while the files are opened. Never paste it into a chat:
chats go into the vault. If the settings copy has a key of its own, send both. `KB_OFFSITE_PROOF_DAYS` in `.env` reminds
you.

When all of this works, run `make deploy` once. It also signs the scripts of the session hooks, so that every machine
can update itself (step 8). Until then the morning push says that they are not signed. Hooks from before signed updates
never update themselves. The morning push names each such machine once, the nightly report every day. On each with
old hooks and no `~/.claude/kb-trust/allowed_signers`, run `bash ~/.claude/hooks/update.sh` once by hand. Look for
`updates:  by themselves`.

## 6. A public address (optional)

Needed for claude.ai, for phones, and for the sessions of other machines, also those in your own network: every
port of this server listens on `127.0.0.1` only. You need a Cloudflare tunnel and a Google OAuth client.

1. Put the tunnel's token into `cloudflared.env` as `TUNNEL_TOKEN=…`.
2. Put `GOOGLE_CLIENT_ID=…` and `GOOGLE_CLIENT_SECRET=…` into `oauth.env`.
3. In `.env`, change the three addresses from step 2 to the public ones, and set `KB_WEB_ALLOWED_EMAILS`
   (your Google account) and `COMPOSE_PROFILES=public`.
4. Set up the tunnel's addresses and Google's redirect addresses as in [PUBLIC_ADDRESS.md](PUBLIC_ADDRESS.md).
5. `chmod 600 *.env`. The connector keeps its sign-ins in a volume, and Docker makes a new volume for root. Hand it over
   once, or `kb-mcp-public` cannot write there and restarts without end:

   ```bash
   docker compose run --rm --no-deps --user 0 --entrypoint chown kb-mcp-public \
     -R "$(id -u):$(id -g)" /home/app/.local/share/fastmcp
   ```

6. `make up`.

`docker compose stop kb-cloudflared` closes the public address at once.

**Another machine** then gets the session hooks with `kb_setup`, as in [README.md](../README.md) §6. Without a public
address it works through SSH, as long as the tunnel is open: run
`ssh -N -L 8321:127.0.0.1:8321 -L 8322:127.0.0.1:8322 <server>` on that machine, ask Claude Code on the server for
`kb_setup(project="…")`, and run the block from its reply on the other machine as it is.

**Push notifications.** With `ntfy` in `COMPOSE_PROFILES` the server runs its own push service. It needs the file
`ntfy.env`, `NTFY_BASE_URL` in `.env`, and an address in the tunnel that leads to `http://ntfy:80`. It runs as user
1000, but Docker makes its volume for root. Hand the volume over once, then run `make up`:

```bash
docker compose run --rm --no-deps --user 0 --entrypoint chown ntfy -R 1000:1000 /var/lib/ntfy
```

## 7. A test set for search quality (optional)

The nightly pass can replay questions with known answers and report when search gets worse. Copy
`eval/golden.example.yaml` to `eval/golden.yaml` and write your own, with the ids of your items. Without that
file the step is skipped. The file quotes your own knowledge, so `.gitignore` keeps it out of the repository.

`make eval` runs the test by hand. It checks the whole file first and names a mistake by the number of the case; the
morning push does the same. It prints the cases by number too, and the questions only with
`make eval EVAL_FLAGS=--text`.

## 8. Updates

```bash
git pull && uv sync
make migrate
make deploy
```

`make deploy` refuses while the nightly pass is running, or when something is not ready, and says why. It does not
install systemd units: when the installed ones differ from the new version, or some are new, it names them, and
`bash scripts/install_systemd.sh` installs them. That also switches the nightly pass and the reminder for the triage on
again: disable what you do not want once more, as in step 5.

claude.ai does not notice that a version brought new tools: disconnect the connector in its settings and connect it
again. Claude Code asks for the tools at every start.

To try the new version on a copy of your own data first:

```bash
sudo apt install bubblewrap socat zstd
git fetch && git worktree add ~/kb-next origin/master && (cd ~/kb-next && uv sync)
make trial TRIAL_FLAGS="--tree ~/kb-next"
```

This loads the newest backup into a throwaway database, starts that version on it, prints a table and deletes the copy
again. The copy has no network, so it cannot touch the vault or send a notice. It needs ten times the size of the dump
as free disk space. `scripts/trial.sh --help` lists what else it can do, for example open a shell in the copy.

Last, `make deploy` signs the session hooks if they changed, and each machine installs them by itself a week later
([SHARING.md](../SHARING.md#25-enrolment-codes)). `uv run kb hooks list` shows the releases,
`uv run kb hooks withdraw <number>` takes a bad one back (after that week it only stops the machines that do not have it
yet), and `uv run kb hooks release --stable` sends the current scripts out at once. A repair does not stop the release
that it repairs, and `--stable` releases the same scripts a second time. So `make deploy` and `withdraw` name the
releases that still go out, with the command that takes each one back. Only when the scripts go back to an earlier state
is what came in between taken back by itself.

The key for this, `hook-release.key`, is made on the first release. It lies in this folder, and git overlooks it, also
beside an older version. Every machine knows its public half, so keep it: it is part of the encrypted settings copy
(step 5). If it is lost, delete everything in `~/kb/hook-releases`, run `uv run kb hooks release --stable`, and on each
machine delete `~/.claude/kb-trust` and run `~/.claude/hooks/update.sh`.

The owner can connect an allowlisted Google Drive account on `/backups`. The web container stores
the Drive token and account email under `~/kb/webconf/rclone`; the host reads the OAuth client ID
and secret from the repository's `oauth.env` and renders its own configuration in the host-only
`~/kb/offsite-rclone` directory. Existing web-written rclone configurations need no manual migration:
the host reads only their Drive token until the account is reconnected. The Drive destination is
`gdrive:kb-backups`. The page shows the recovery recipient fingerprint and asks for confirmation
before replacing a recovery key.

## 9. Restore a backup

There are two ways, and they meet in 9.6:

- **A new machine:** the server is gone. The copies on Drive or on the backup disk are left. Do 9.1 and 9.2, then go on
  with 9.6.
- **Into this server:** it runs, but the database has lost rows. Skip 9.2.

**Not rehearsed.** Nobody has followed this chapter from start to end. Proven is only that a dump loads into an empty
database with `ON_ERROR_STOP` (the restore drill), and that the settings copy unpacks completely (a test). Not tried:
the load as one transaction, `make rescue` with a real database, setting the damaged database aside, the container
stores, the units on a new machine, and setting the machines back. Read a step before you run it.

Each step ends with what you must see. Do not go on before you see it. `DATE` is the night that you restore. Run
everything in `~/kb/repo`, except in 9.1.

### 9.1 The files

| File | Holds | Opens with |
|---|---|---|
| `kb-DATE.sql.zst` | the database | from Drive (`.age`): the recovery key of `/backups` |
| `kb-raw-DATE.tar.zst` | the originals | from Drive (`.age`): the same key |
| `kb-secrets-DATE.tar.age` | settings files, the key that signs the hooks, ntfy users, connector sign-ins | the key to `KB_SECRETS_RECIPIENT` |

They are in `~/kb/backups`, in `KB_ARCHIVE_DIR` on the backup disk, and in the folder `kb-backups` in Drive. Copy them
into a folder of their own. Drive keeps the newest `KB_OFFSITE_KEEP` of each kind and always keeps the newest night
with all three files. Leave a file that ends in `.suspect` alone: something was missing already when it was made.

```bash
mkdir -m 700 ~/restore      # put the files here
```

**You see** three files with the same date, as large as where they came from: `ls -l ~/restore`.

Files that end in `.age` need the program `age` and the private key. On a new machine the script in 9.2 opens them. For
this server do it by hand, and do not leave the key here:

```bash
cd ~/restore
age -d -i KEYFILE -o kb-DATE.sql.zst kb-DATE.sql.zst.age              # only files from Drive
age -d -i KEYFILE -o kb-raw-DATE.tar.zst kb-raw-DATE.tar.zst.age      # only files from Drive
age -d -i KEYFILE kb-secrets-DATE.tar.age | tar -xif - -C ~/restore   # only if you need an old settings file
zstd -t kb-DATE.sql.zst kb-raw-DATE.tar.zst                           # both must be whole
```

The settings copy is several archives, one behind the other. Without `-i`, tar stops after the first and says nothing.

What a new machine gets from these files, and what not:

- **In the settings copy:** `.env`, `oauth.env`, `cloudflared.env`, `ntfy.env`, the private search test (`eval/`), the
  key that signs the hooks and its public half, the phone users of ntfy, and the sign-ins of the connector.
  The settings copy also holds `master.bundle`, with the commits on `master` that were never pushed.
- **In no copy:** the models and the reranker (9.2), the server's access to Drive, `~/.claude/notify.env` (both 9.11),
  the repositories that `KB_GIT_REPOS` names, and the signed releases of the hooks. `uv run kb hooks release` makes a
  new one with the old key.
- **To renew:** after a fire or a broken disk nothing. After a theft everything that lay on the disk in plain text: the
  tokens, passwords and client secrets in the four settings files, the token of every machine
  (`uv run kb principal rotate NAME`), the key that signs the hooks (step 8), and the server's access to Drive, which
  you take away in your Google account. Not the recovery key: it was never on the server.

### 9.2 A new machine

1. Do step 1 above, and step 3 without its two `ollama pull` lines. Leave out steps 2, 4 and 5: the settings come from
   the copy, and the rest comes below, in another order. Install `age` too: `sudo apt install age`. The home folder must
   have the same path as before, because the database holds full paths to the originals. The disk needs fifteen times
   the size of the dump as free space.

   **You see** version 2.24 or newer with `docker compose version`, and the old path with `echo ~`.

2. Get the three files (9.1). From Drive that goes with a browser and your Google account: the server's own access to it
   died with the server.

3. Bring the vault back. The script asks for the recovery key and shows nothing. If the settings copy has a key of its
   own, paste both together, as one text.

   ```bash
   make rescue DIR=~/restore
   ```

   It opens the copies, puts the settings back, loads the database, compares the numbers with the dump, unpacks the
   originals, starts the services and asks them. It refuses on a machine that has a vault. If it is cut off, run it
   again: it goes on where it stopped. The tunnel, the notices and the copies to Drive stay off, and their old lines
   wait in `go-live.env`.

   **You see** `rescue: the vault answers`, and above it a table in which no line says `failed`.

4. Load every model that this names with `ollama pull`. Begin with `KB_EMBED_MODEL`, because saving needs it. The
   others are for the nightly pass and for deep search, and can load while you go on.

   ```bash
   grep -E '^KB_.*(MODELS?|ENSEMBLE|JUDGE)=' .env    # the models that the old server used
   ```

   If `.env` sets `KB_RERANK_URL`, set that service up again too
   ([deploy/system/README.md](../deploy/system/README.md)); until then search works without it.

   **You see** each of them with `ollama list`. Go on with 9.6.

### 9.3 Into this server: stop every writer, set the damaged database aside

End the Claude Code sessions on this server first. Their hooks write into the database too.

```bash
docker stop kb-cloudflared kb-mcp-public kb-mcp kb-rest kb-web     # a name you do not have is only reported
systemctl --user list-units --plain --no-legend 'kb-*.timer' | awk '{print $1}' > ~/restore/timers.txt
xargs systemctl --user stop < ~/restore/timers.txt
systemctl --user stop kb-worker.service kb-consolidate.service kb-backup.service kb-backup-local.service
grep ^COMPOSE_PROFILES= .env                               # write this down for 9.9
sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=/' .env    # nothing is public before 9.9
docker exec kb-db psql -U kb -d postgres \
  -c 'ALTER DATABASE kb RENAME TO kb_damaged' -c 'CREATE DATABASE kb'
rm -f ~/kb/state/{answers,battery-pause,contradiction-blanks,summary-attempts}.json    # notes about the old rows
```

If it says that other users are accessing the database, something still runs. Keep `kb_damaged`: it can hold rows that
are newer than the dump. No backup includes it. Do not restart the machine before 9.11, or the timers come back.

**You see** of the names that begin with `kb-` only `kb-db`, and perhaps `kb-ntfy`, with
`docker ps --format '{{.Names}}'`.

### 9.4 Load the dump into the empty database

```bash
docker compose up -d --wait db     # the database alone
{ echo 'BEGIN;' && zstd -dc ~/restore/kb-DATE.sql.zst && echo 'COMMIT;'; } |
  docker exec -i kb-db psql -U kb -d kb -q -v ON_ERROR_STOP=1 -f - > /dev/null
```

This takes a while, because the vector index is built again. No message means that all of it is in. After an error, or
when your connection breaks, none of it is: remove the cause and run it again. Do not run `make migrate` before this.
The dump brings its own tables, and with tables in place it stops at the first one.

Now compare what the file holds with what the database holds:

```bash
zstd -dc ~/restore/kb-DATE.sql.zst | awk '
  /^COPY public\.(items|chunks|relations) /{t=$2; n[t]=0; next} /^\\\.$/{t=""} t{n[t]++}
  END{for (t in n) print t, n[t]}' | sort
for t in chunks items relations; do
  echo "$t: $(docker exec kb-db psql -U kb -d kb -Atc "SELECT count(*) FROM $t")"
done
```

**You see** the same three numbers twice.

### 9.5 Before anything writes

```bash
docker exec kb-db psql -U kb -d kb -v ON_ERROR_STOP=1 -c "SELECT setval(format('%I.%I', schemaname,
  sequencename)::regclass, coalesce(last_value, 1) + 1000000) FROM pg_sequences WHERE schemaname = 'public'"
make migrate
docker exec kb-db psql -U kb -d kb -c ANALYZE     # a dump holds no statistics, and search reads them
```

The first command raises every id counter. The ids that were given out after the dump still stand in open sessions and
in notes. Without it new rows would get them, and a correction would hit the wrong item.

**You see** a line for each counter, then `applied` with the name of each newer migration or `no pending migrations`,
then `ANALYZE`.

### 9.6 Tokens

The database knows the tokens of the night of the dump. Go through the list:

```bash
uv run kb principal list
uv run kb principal revoke NAME     # you had revoked it after the dump: it works again
uv run kb principal rotate NAME     # it was replaced after the dump: the old secret works again, the new one does not
```

Do not revoke a token that was only replaced: nothing is issued under a revoked name until `kb principal restore`.
`rotate` ends the old secret and prints a new one, once. It goes into `~/.claude/kb-tokens.env` on that machine. A
share that you had taken back is there again too: `uv run kb principal ungrant NAME PROJECT`.

**You see** nobody as `active` in the list who should not be.

### 9.7 How far each session is stored

```bash
{ echo owner; uv run kb principal list | awk '$1 ~ /@/ && !/REVOKED/ {print $1}'; } |
  while read -r box; do uv run kb queue coverage --box "$box" < /dev/null; done > ~/restore/seeds.txt
```

Do this before the services start, on a new machine before 9.9 opens the tunnel. The first new piece of a session
hides the gap before it.

**You see** a line `queue coverage for box NAME` for `owner` and for each machine in `~/restore/seeds.txt`.

### 9.8 The originals and the container stores

**Into this server**, the originals:

```bash
zstd -dc ~/restore/kb-raw-DATE.tar.zst | tar --skip-old-files -xf - -C ~/kb/raw     # adds what is missing
```

**On a new machine**, the sign-ins of the connector and the ntfy users. Leave out what the old server did not have:

```bash
docker compose build kb-mcp
docker compose --profile public --profile ntfy create     # containers and volumes; nothing starts
docker cp ~/restore/rescue/open/settings/fastmcp/. kb-mcp-public:/home/app/.local/share/fastmcp
docker cp ~/restore/rescue/open/settings/user.db kb-ntfy:/var/lib/ntfy/user.db
docker cp ~/restore/rescue/open/settings/user.db-wal kb-ntfy:/var/lib/ntfy/user.db-wal     # if there is one
docker compose run --rm --no-deps --user 0 --entrypoint chown kb-mcp-public \
  -R "$(id -u):$(id -g)" /home/app/.local/share/fastmcp
docker compose run --rm --no-deps --user 0 --entrypoint chown ntfy -R 1000:1000 /var/lib/ntfy
```

The last two commands hand the volumes to the services. Docker makes them for root.

**You see** no error message.

### 9.9 Start, check, then open the tunnel

```bash
make up
bash scripts/install_systemd.sh         # new machine only
systemctl --user stop 'kb-*.timer'      # new machine only
uv run kb search "something that you know is in there"
```

On a new machine the second line installs the units of step 5: the containers reach Ollama only through one of them.
It starts the timers too. They must wait until 9.11, so the third line stops them. As in 9.3, do not restart the
machine before that, or they come back.

**You see** the note that you know. Look at the page too: `http://127.0.0.1:8323`.

Only when all of it is right, open the tunnel. Into this server: put the old value of `COMPOSE_PROFILES` back into
`.env` and run `make up` again. On a new machine the old lines wait in a file:

```bash
sed -i -E '/^(COMPOSE_PROFILES|KB_NOTIFY_URL|KB_OFFSITE_ENABLED)=/d' .env
cat go-live.env >> .env && rm go-live.env
make up
systemctl --user restart kb-worker.service
```

**The old server must never start as it was.** It has the same tunnel token, so it would get a part of all requests,
and its nightly backup would delete copies on Drive. If it comes back to life, take it off the network first, and
delete `cloudflared.env`, `~/kb/webconf` and `~/kb/offsite-rclone` there.

**You see** `401` from outside, because the public address asks for a sign-in:
`curl -s -o /dev/null -w '%{http_code}\n' https://kb.example.com/mcp`.

### 9.10 The machines

They need no new address: theirs leads to the tunnel, and its token was in the settings copy. But each machine
believes that the server has everything it sent. For each session that was open after the dump, the server's own ones
too, set it back to the seed in `seeds.txt`, then send the rest:

```bash
~/.claude/hooks/kb-flush-backfill.sh                          # the sessions, with their ids
~/.claude/hooks/kb-flush-backfill.sh --seed SESSION BYTES
~/.claude/hooks/kb-flush-backfill.sh --push
```

Use 0 for a session that the list does not have, or that says `REFUSED`. Some text is then read twice, which costs only
time. If `~/.claude/hooks/flush-session.log` says `NEEDS TOKEN: the KB refused`, the machine needs a new token: run the
block that the tool `kb_setup` prints for that project. What was saved by hand after the dump is gone: save it again.
Drop inbox files again.

**You see** `failed=0 deferred=0` in the last line of `--push`.

### 9.11 Backups, notices, and the timers last

1. New machine: `/backups` has forgotten Drive. Connect it again, download a new recovery key, and switch the nightly
   copies on. Keep the old key: the older copies open only with that one. If the backup disk is gone too, empty
   `KB_ARCHIVE_DIR` in `.env`, or every backup fails.
2. New machine: the notices of failed units need `~/.claude/notify.env`, which no backup holds. Install the session
   hooks on the server again, then send a test notice. It must arrive; if not, `~/.claude/hooks/notify-fail.log` says
   why.

   ```bash
   KB_TOKEN=$(sed -n 's/^KB_TOKEN=//p' .env) KB_DIR=~/kb/repo KB_REST_URL=http://127.0.0.1:8322 \
     bash contrib/claude/kb-session-flush/install.sh
   systemctl --user start kb-notify-fail@test.service
   ```

3. Make a backup. An older dump has fewer rows than the last backup here, so say once that this is right. It also goes
   to Drive and to the backup disk, if they are on: `bash scripts/backup.sh --accept-fewer`
4. Start the timers. One that missed its time runs at once, so this comes last.
   - New machine: `systemctl --user start kb-backup.timer kb-consolidate.timer kb-triage-reminder.timer`. Without a
     graphics card, switch the nightly pass off instead, as in step 5. Then `systemctl --user enable --now` what you had
     enabled by hand: `kb-restore-test.timer`, `kb-ac-restore.timer`, `kb-cloudflared-refresh.timer`.
   - Into this server: `systemctl --user start kb-worker.service`, then
     `grep -v kb-consolidate-boot ~/restore/timers.txt | xargs systemctl --user start`. The one left out comes back with
     the next start of the machine. Started now, it would begin a whole nightly pass at once.

**You see** a next time for each of them with `systemctl --user list-timers 'kb-*'`, and the next morning a message.

After two good nights delete `~/restore`: it holds the settings in plain text. When nothing is missing any more, drop
the damaged database: `docker exec kb-db psql -U kb -d postgres -c 'DROP DATABASE kb_damaged'`.
