.PHONY: up down migrate deploy test hooktest hooktest-win lint eval mcp worker consolidate backup restore-test trial rescue seed reembed sync-assets help

help:
	@echo "targets: up down migrate deploy test hooktest hooktest-win lint eval mcp worker consolidate backup restore-test trial rescue seed reembed sync-assets"

up:
	docker compose --env-file .env up -d
	@echo "waiting for kb-db to be healthy..."
	@for i in $$(seq 1 40); do \
	  s=$$(docker inspect -f '{{.State.Health.Status}}' kb-db 2>/dev/null || echo none); \
	  if [ "$$s" = healthy ]; then echo "kb-db healthy"; exit 0; fi; \
	  sleep 1; \
	done; echo "kb-db did not become healthy in time"; exit 1

down:
	docker compose --env-file .env down

migrate:
	uv run python -m kbcore.migrate

test:
	uv run pytest

# Roll a LANDED commit out (runbook KB 68364 steps 2-5), all in scripts/deploy.sh:
# read-only refusals first (not the live tree, not master or dirty, the nightly
# running, the venv out of sync, a worker job in flight, a pending migration);
# then build kb-app with BuildKit and no `docker pull` (one legacy-builder retry on
# the AdGuard/BuildKit registry-DNS failure, KB 1189); re-check; then try-restart
# kb-worker and `up -d --no-deps` this server's app containers; then verify the worker,
# the images, the startups, the DB path and the endpoints.
# `make deploy DEPLOY_FLAGS=--dry-run` runs only the read-only checks.
deploy:
	bash scripts/deploy.sh $(DEPLOY_FLAGS)

# Hermetic containerised rig for the Claude Code session hooks (tests/hookrig).
# Talks only to a stub it starts on an --internal docker network; never touches
# the live KB, the live DB, or the host's ~/.claude. No `uv`/DB needed.
hooktest:
	bash tests/hookrig/run.sh

# The REAL-Windows lane: the same skill and the same assertion library, run on
# an actual Windows box over WinRM (Git Bash, genuine System32 timeout.exe, real
# cygpath/EXEPATH, .exe JSON tools, CRLF risk). Opt-in: needs a reachable host
# and a gitignored .windows with WIN_IP/WIN_USER/WIN_PASSWORD. Sandboxed under
# the remote TEMP dir with a tripwire on the host's real ~/.claude.
hooktest-win:
	bash tests/hookrig/run-windows.sh

lint:
	uv run ruff check --fix .
	uv run ruff format .

eval:
	uv run python eval/run_eval.py $(EVAL_FLAGS)

mcp:
	uv run python -m kbmcp.server

worker:
	uv run python -m kbworker.watcher

consolidate:
	uv run python -m kbworker.consolidate

seed:
	uv run kb seed

reembed:
	uv run kb reembed

# Re-sync the shipped hook assets from their canonical home. contrib/ is the
# source of truth; src/kbmcp/setup_assets/ is package data the container ships.
# The test_setup_assets_match_contrib drift test is the tripwire.
sync-assets:
	cp contrib/claude/kb-session-flush/* src/kbmcp/setup_assets/

backup:
	bash scripts/backup.sh

restore-test:
	bash scripts/restore_test.sh

# A running copy of the vault from last night's backup, tried and thrown away. It has no network.
# Other code on the same data: make trial TRIAL_FLAGS="--tree DIR". All flags: scripts/trial.sh --help
trial:
	bash scripts/trial.sh $(TRIAL_FLAGS)

# The vault comes back on an EMPTY machine: make rescue DIR=~/restore, the folder with the copies of
# one night. It refuses where there is a vault already. docs/INSTALL.md, chapter 9.
rescue:
	bash scripts/rescue.sh $(DIR)
