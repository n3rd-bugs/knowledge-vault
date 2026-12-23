# Setting up a new server

This gives one machine its own Knowledge Vault: database, MCP server, REST API and web page. At first
nothing is reachable from outside the machine. Steps 1 to 5 are the core; 6 to 8 are optional.

## What you need

- Linux with systemd, Docker with Compose 2.24 or newer, `git`, `make`, `zstd`, and
  [uv](https://docs.astral.sh/uv/). Python comes with uv.
- [Ollama](https://ollama.com). With the settings below the models take about 11 GB of disk.
- A graphics card for the nightly pass, which reads whole sessions with a language model. The numbers in this
  repository were measured on a 16 GB card. On a smaller card choose a smaller `KB_EXTRACT_MODEL`. Without a
  card, saving and searching work, but leave the nightly pass off (step 5).

## 1. The code

The services expect the repository at `~/kb/repo`, so link it there:

```bash
git clone <this repository> ~/knowledge-vault
mkdir -p ~/kb/{raw,inbox,backups,state,webconf,cache}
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
a request that came through the tunnel). Give every other machine or program a token of its own (step 4). The
database password is fixed at the first start; changing it in `.env` later does not change it in the database.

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

This installs and starts the watcher for `~/kb/inbox`, a backup at 00:30 and the nightly pass at 01:30. On
weekdays `KB_DRAIN_DEADLINE` stops it at noon; at the weekend it reads until the queue is empty, at the latest until
10 hours before Monday (`KB_DRAIN_WEEKEND_TAIL_HOURS`). The start times are in `systemd/*.timer`. Without a graphics
card, switch the nightly pass off again:

```bash
systemctl --user disable --now kb-consolidate.timer kb-consolidate-boot.timer
```

Backups are in `~/kb/backups`, on the same disk. For a copy elsewhere, see `KB_OFFSITE_ENABLED` and
`KB_ARCHIVE_DIR` in `.env.example`; for an encrypted copy of `.env` itself, set `KB_SECRETS_RECIPIENT` there
to the public half of an age key kept off this box. To restore the settings file with that key:

```bash
mkdir -p <dir>
age -d -i <identity> kb-secrets-DATE.tar.age | tar -xf - -C <dir>
```

## 6. A public address (optional)

Needed for claude.ai, for phones, and for machines outside your network. You need a Cloudflare tunnel and a
Google OAuth client.

1. Put the tunnel's token into `cloudflared.env` as `TUNNEL_TOKEN=…`.
2. Put `GOOGLE_CLIENT_ID=…` and `GOOGLE_CLIENT_SECRET=…` into `oauth.env`.
3. In `.env`, change the three addresses from step 2 to the public ones, and set `KB_WEB_ALLOWED_EMAILS`
   (your Google account) and `COMPOSE_PROFILES=public`.
4. Set up the tunnel's addresses and Google's redirect addresses as in [PUBLIC_ADDRESS.md](PUBLIC_ADDRESS.md).
5. `chmod 600 *.env`, then `make up`.

`docker compose stop kb-cloudflared` closes the public address at once.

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
install systemd units: when the installed ones differ from the new version, it names them, and
`bash scripts/install_systemd.sh` installs them. That also switches the nightly pass on again; without a graphics
card, disable it again as in step 5.

The owner can connect an allowlisted Google Drive account on `/backups`. The web container stores
the Drive token and account email under `~/kb/webconf/rclone`; the host reads the OAuth client ID
and secret from the repository's `oauth.env` and renders its own configuration in the host-only
`~/kb/offsite-rclone` directory. Existing web-written rclone configurations need no manual migration:
the host reads only their Drive token until the account is reconnected. The Drive destination is
`gdrive:kb-backups`. The page shows the recovery recipient fingerprint and asks for confirmation
before replacing a recovery key.

### Rebuild from the offsite copy

Fetch the newest `kb-secrets-*.tar.age`, `kb-*.sql.zst.age`, and, if used,
`kb-raw-*.tar.zst.age` from the configured offsite remote. With the owner's
off-box age identity, decrypt the settings bundle into a private scratch directory:

```sh
mkdir -m 700 restore-scratch
age -d -i /path/to/owner-key kb-secrets-DATE.tar.age | tar -xif - -C restore-scratch
age -d -i /path/to/owner-key -o kb-DATE.sql.zst kb-DATE.sql.zst.age
```

Restore the settings files to the repository and the ntfy and FastMCP stores to
their original container volume paths, start the services with `docker compose up -d`,
then restore the dump with `zstd -dc kb-DATE.sql.zst | docker exec -i kb-db psql -U kb -d kb`.
Restore the raw archive to `KB_RAW` as well if present. The `-i` tar option is
required because the encrypted stream contains concatenated tar archives.
