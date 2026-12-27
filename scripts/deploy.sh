#!/usr/bin/env bash
# deploy.sh — roll a LANDED commit out to the KB services: `make deploy` (runbook KB 68364).
#
# Landing itself — the ff-merge to master, runbook step 1 — stays a manual git step taken
# while the nightly is inactive. This script is steps 2-5, in the order that keeps a failure
# harmless: everything that can fail without touching production runs first.
#
#   preflight (read-only; any doubt REFUSES, exit 2, nothing changed)
#     - one deploy at a time (flock);
#     - this checkout IS the live tree: the one kb-worker and the nightly run from (their
#       WorkingDirectory, ~/kb/repo resolved) and the running stack was started from. A
#       worktree passes every other check, and building it would retag the one global
#       kb-app:latest with unlanded code;
#     - HEAD is the main branch; no tracked change anywhere; no untracked file under the
#       build inputs (COPY src bakes those in);
#     - kb-consolidate and its boot catch-up are inactive or failed and no start job is
#       queued. They are Type=oneshot: through a whole run systemd says 'activating',
#       never 'active', so `is-active` alone would never refuse;
#     - the host venv matches uv.lock and imports the landed code (a worker that dies on
#       an ImportError still reads 'active' for a second, and the nightly would die too);
#     - kb-worker is running, or failed (a crash loop the landing may fix); a worker
#       someone STOPPED is left alone: start it first;
#     - no on-demand job is running in kb-worker, and the schema is current
#       (kbcore.deploy_check: an orphaned 'running' row of a gone worker is reported, not
#       blocking; a pending migration refuses — make migrate first).
#   build    docker compose build kb-mcp kb-rest (kb-mcp carries the build section; all four
#            app containers run the resulting kb-app:latest). NO `docker pull`: the
#            Dockerfile copies uv from the MOVING tag ghcr.io/astral-sh/uv:latest and a
#            deploy builds in the cached image. BuildKit first, as the runbook; on a
#            registry DNS failure (KB 1189: this host's resolver is AdGuard on loopback,
#            which BuildKit's build namespace cannot reach) it retries once with the
#            legacy builder, which gets Docker's public fallback resolver. A failed build
#            exits with nothing live changed, and so does a refusal after it: the tag is
#            put back on the image the containers run.
#   re-check the nightly and the jobs (the build takes minutes), then, back to back:
#            systemctl --user try-restart kb-worker.service (it keeps the code it started
#            with; a failed worker gets reset-failed + restart) and
#            docker compose up -d --no-deps with every app service of this server, so none
#            is left on the old image: those that COMPOSE_PROFILES switches on, plus any that
#            runs now. --no-deps so the db, kb-cloudflared and ntfy are never started or
#            recreated. Never a bare `docker compose up -d`.
#   verify   kb-worker logs 'watching inbox' with no Traceback before it (its startup; an
#            error its loop handles afterwards is a NOTE), then holds its pid and restart
#            count through a settle window; each container runs the new image — a
#            recreated one started cleanly (no restart, no Traceback before 'Uvicorn running
#            on'), a kept one (its image did not change) is running; kb-mcp and kb-rest
#            reach kb-db (a well-formed but unknown kbg_ token forces the token lookup:
#            401 = the DB answered, 503 = it did not); the owner's /api/stats answers 200
#            from inside kb-rest (the token never leaves the container); with
#            kb-cloudflared running, the public /mcp, /api/stats and / answer 401/401/302
#            (a stopped tunnel is the kill switch: skipped, never started). A 4xx is never
#            retried (kb-rest pages the owner on a burst of 401s). Every check runs; any
#            failure exits 1 listing them all, with the way back to the image the
#            containers ran before (read from them, not from the tag) when they are at fault.
#   release  only after all that: `kb hooks release` signs the session hooks that went live,
#            when they changed (kbcore.hook_release), and kb-rest has to find the release.
#            Machines install them a week later.
#
# Every compose call names the running stack's project and this compose file, so a run
# from the ~/kb/repo symlink cannot address an empty project called 'repo'. Nothing here
# prints an environment: URLs and ports are read from the containers by exact key.
#
# Flags: --dry-run runs the read-only preflight and prints the plan (exit 2 if it would
# refuse). Seams (tests): KB_DEPLOY_PYTHON (the host venv's python), KB_DEPLOY_BRANCH
# (master), KB_DEPLOY_WAIT (90 s: readiness polls), KB_DEPLOY_SETTLE (8 s: worker settle,
# > 2 x RestartSec), KB_DEPLOY_LOCK (the flock file).
set -euo pipefail
umask 077

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PYTHON_BIN="${KB_DEPLOY_PYTHON:-${REPO_DIR}/.venv/bin/python}"
MAIN_BRANCH="${KB_DEPLOY_BRANCH:-master}"
WAIT_S="${KB_DEPLOY_WAIT:-90}"
SETTLE_S="${KB_DEPLOY_SETTLE:-8}"
LOCK_FILE="${KB_DEPLOY_LOCK:-${XDG_RUNTIME_DIR:-/tmp}/kb-deploy.lock}"
APP_SERVICES=(kb-mcp kb-mcp-public kb-rest kb-web)
SERVICES=() # the ones of them that this server has (app_services)
BUILD_INPUTS=(src vendor migrations pyproject.toml uv.lock PLAN.md Dockerfile docker-compose.yml)
NIGHTLY_UNITS=(kb-consolidate.service kb-consolidate-boot.service kb-backup.service kb-backup-local.service)
WORKER=kb-worker.service
# Well-formed, held by no store: it forces the DB-backed token lookup (a constant, not a secret).
PROBE_TOKEN="kbg_0000000000000000000000000000000000000000"

DRY_RUN=0
for arg in "$@"; do
  case "${arg}" in
    --dry-run) DRY_RUN=1 ;;
    -h | --help) sed -n '2,65p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "deploy: unknown flag '${arg}' (only --dry-run)" >&2; exit 2 ;;
  esac
done
cd "${REPO_DIR}"

PROJECT=""
OLD_IMAGE="" # what the containers run before the deploy: the way back
NEW_IMAGE=""
BUILT=0      # kb-app:latest may have moved: a refusal puts it back
ISSUES=()    # verification failures, all reported together
ROLLBACK=0   # a container is at fault: print the way back

say() { printf 'deploy: %s\n' "$*"; }
refuse() {
  local note=""
  if ((BUILT)) && [[ -n "${OLD_IMAGE}" && "${NEW_IMAGE}" != "${OLD_IMAGE}" ]]; then
    if docker tag "${OLD_IMAGE}" kb-app:latest 2>/dev/null; then
      note=" (kb-app:latest put back on ${OLD_IMAGE:7:12}, the image the containers run)"
    else
      note=" (kb-app:latest could NOT be put back: docker tag ${OLD_IMAGE} kb-app:latest)"
    fi
  fi
  printf 'deploy: REFUSED, nothing changed — %s%s\n' "$*" "${note}" >&2
  exit 2
}
fail() { # a failure before the live steps (the build): nothing live changed
  printf 'deploy: FAILED, nothing live changed — %s\n' "$*" >&2
  exit 1
}
issue() { ISSUES+=("$1"); ((${2:-0})) && ROLLBACK=1; return 0; }
compose() { docker compose -p "${PROJECT}" -f "${REPO_DIR}/docker-compose.yml" "$@"; }
unit_prop() { systemctl --user show -p "$2" --value "$1" 2>/dev/null || true; }
container_env() { # <container> <KEY>: one value by exact key (the environment holds secrets)
  docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1" \
    | awk -v k="$2=" 'index($0, k) == 1 && !found { print substr($0, length(k) + 1); found = 1 }'
}

# --- preflight (read-only) ----------------------------------------------------
check_tree() {
  local wd label_dir branch
  wd="$(unit_prop "${WORKER}" WorkingDirectory)"
  [[ -n "${wd}" && "$(readlink -f "${wd}")" == "${REPO_DIR}" ]] ||
    refuse "${REPO_DIR} is not the live tree (kb-worker runs from ${wd:-an unknown directory}): deploy from there"
  PROJECT="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' kb-mcp 2>/dev/null || true)"
  label_dir="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' kb-mcp 2>/dev/null || true)"
  [[ -n "${PROJECT}" ]] || refuse "no running kb-mcp to take the compose project from: bring the stack up first (make up)"
  [[ -n "${label_dir}" && "$(readlink -f "${label_dir}")" == "${REPO_DIR}" ]] ||
    refuse "the running stack was started from ${label_dir:-an unknown directory}, not ${REPO_DIR}"
  branch="$(git symbolic-ref --short -q HEAD || true)"
  [[ "${branch}" == "${MAIN_BRANCH}" ]] || refuse "HEAD is ${branch:-detached}, not ${MAIN_BRANCH}: land first (runbook step 1)"
  [[ -z "$(git status --porcelain --untracked-files=no)" ]] ||
    refuse "uncommitted changes to tracked files: the image and the nightly would run them"
  [[ -z "$(git status --porcelain --untracked-files=all -- "${BUILD_INPUTS[@]}")" ]] ||
    refuse "untracked files under the build inputs (${BUILD_INPUTS[*]}): the image would bake them in"
}

check_nightly() {
  local unit load active queued
  for unit in "${NIGHTLY_UNITS[@]}"; do
    load="$(unit_prop "${unit}" LoadState)"
    # The boot catch-up is optional on another host; the nightly itself must be readable.
    [[ "${load}" == "not-found" && "${unit}" != "${NIGHTLY_UNITS[0]}" ]] && continue
    active="$(unit_prop "${unit}" ActiveState)"
    if [[ "${load}" != "loaded" ]] || [[ "${active}" != "inactive" && "${active}" != "failed" ]]; then
      refuse "${unit} is ${active:-unreadable} (${load:-no unit state}): deploy after the unit finishes"
    fi
  done
  # Captured first: `systemctl | grep -q` under pipefail reads a match as a failure.
  queued="$(systemctl --user list-jobs --no-legend 2>/dev/null || true)"
  if grep -Eq 'kb-consolidate|kb-backup' <<<"${queued}"; then
    refuse "a nightly or backup start job is queued: deploy after it"
  fi
}

check_worker() { # sets RESTART: how the live step restarts the worker
  local state
  state="$(unit_prop "${WORKER}" ActiveState)"
  case "${state}" in
    active | reloading) RESTART=(try-restart "${WORKER}") ;;
    failed | activating) RESTART=(restart "${WORKER}") ;; # a crash loop the landing may fix
    *) refuse "kb-worker is ${state:-unreadable}: someone stopped it — start it (systemctl --user start ${WORKER}), then deploy" ;;
  esac
}

check_venv() {
  uv sync --frozen --check >/dev/null 2>&1 ||
    refuse "the host venv does not match uv.lock: run 'uv sync --frozen' (nightly inactive), then deploy"
  "${PYTHON_BIN}" -c 'import kbworker.watcher, kbworker.consolidate, kbmcp.server, kbrest.server, kbweb.server' >/dev/null 2>&1 ||
    refuse "the host venv cannot import the landed code: kb-worker and the nightly would die on it"
}

worker_start() { # epoch of the live kb-worker's start; 0 when none is running
  local ts
  ts="$(systemctl --user show --timestamp=unix -p ExecMainStartTimestamp --value "${WORKER}" 2>/dev/null || true)"
  ts="${ts#@}"
  if [[ "${ts}" =~ ^[0-9]+$ && "$(unit_prop "${WORKER}" ActiveState)" == "active" ]]; then
    echo "${ts}"
  else
    echo 0
  fi
}

check_db() {
  local out
  if ! out="$("${PYTHON_BIN}" -m kbcore.deploy_check "$(worker_start)" 2>&1)"; then
    refuse "${out##*$'\n'}"
  fi
  say "db: ${out##*$'\n'}"
}

app_services() { # sets SERVICES, for `up`, the checks and the way back alike
  # Compose starts a service that is named even when its profile is off, and stops at the
  # settings file it needs: naming kb-mcp-public broke every update of a local-only server.
  local enabled svc
  enabled="$(compose config --services)" ||
    refuse "docker compose cannot read docker-compose.yml with this .env"
  for svc in "${APP_SERVICES[@]}"; do
    # One that runs without its profile must not stay on the old image either.
    if grep -qxF -- "${svc}" <<<"${enabled}" ||
      [[ "$(docker inspect -f '{{.State.Running}}' "${svc}" 2>/dev/null || true)" == "true" ]]; then
      SERVICES+=("${svc}")
    fi
  done
}

running_image() { # the image the live kb-mcp runs: the way back if this deploy goes wrong
  local cid
  cid="$(compose ps -q kb-mcp 2>/dev/null || true)"
  [[ -n "${cid}" ]] && docker inspect -f '{{.Image}}' "${cid}" 2>/dev/null || true
}

exec 9>"${LOCK_FILE}"
flock -n 9 || refuse "another deploy holds ${LOCK_FILE}"
check_tree
check_nightly
check_worker
check_venv
check_db
app_services
OLD_IMAGE="$(running_image)"
[[ -n "${OLD_IMAGE}" ]] || refuse "cannot read the image kb-mcp runs (the way back): bring the stack up first (make up)"
# The systemd units are installed as COPIES, and nothing here installs them: an old copy goes
# on running the old command, and the deploy still reads as a success.
note_stale_units() {
  local dir="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user" unit stale=""
  for unit in systemd/*.service systemd/*.timer; do
    if [[ -f "${dir}/${unit##*/}" ]]; then
      cmp -s "${unit}" "${dir}/${unit##*/}" || stale+=" ${unit##*/}"
    elif [[ -f "${dir}/kb-worker.service" ]]; then
      stale+=" ${unit##*/} (new)" # the installer copies every unit, so it has not run since
    fi
  done
  [[ -z "${stale}" ]] && return 0
  say "NOTE: installed units differ from this commit:${stale}. While the nightly and the backup are idle: bash scripts/install_systemd.sh"
}
say "preflight ok: $(git rev-parse --short HEAD) on ${MAIN_BRANCH}, compose project ${PROJECT}, running kb-app ${OLD_IMAGE:7:12}"
if ((DRY_RUN)); then
  say "[dry-run] would build kb-app, re-check the nightly and the jobs, ${RESTART[0]} kb-worker, up -d --no-deps ${SERVICES[*]}, then verify"
  note_stale_units
  exit 0
fi

# --- build: nothing live changes ------------------------------------------------
build_log="$(mktemp)"
trap 'rm -f "${build_log}"' EXIT
say "building kb-app"
BUILT=1 # from here a refusal puts the tag back
if ! compose build kb-mcp kb-rest 2>&1 | tee "${build_log}"; then
  grep -qiE 'lookup .* on 127\.|i/o timeout|no such host|server misbehaving' "${build_log}" ||
    fail "the build failed"
  say "BuildKit could not resolve a registry (KB 1189); retrying with the legacy builder"
  DOCKER_BUILDKIT=0 compose build kb-mcp kb-rest || fail "the legacy build failed too"
fi
NEW_IMAGE="$(docker image inspect -f '{{.Id}}' kb-app:latest)"

# --- live: re-check what a build's minutes can change, then back to back -------
check_nightly
check_worker
check_db
deploy_epoch="$(date +%s)"
BUILT=0 # live from here: the new image stays tagged, the way back is printed instead
say "+ systemctl --user ${RESTART[*]}"
if [[ "${RESTART[0]}" == "restart" ]]; then systemctl --user reset-failed "${WORKER}" 2>/dev/null || true; fi
systemctl --user "${RESTART[@]}" || issue "kb-worker did not restart (systemctl --user ${RESTART[*]})"
mkdir -p "${HOME}/kb/hook-releases" # kb-rest mounts it; docker would make it root's
say "+ docker compose up -d --no-deps ${SERVICES[*]}"
compose up -d --no-deps "${SERVICES[@]}" || issue "docker compose up failed" 1

# --- verify: every check runs; the failures are reported together ----------------
verify_worker() {
  local deadline=$((SECONDS + WAIT_S)) log startup pid0 pid1 n0 n1 late
  while :; do
    log="$(journalctl --user -u "${WORKER}" --since "@${deploy_epoch}" -o cat --no-pager 2>/dev/null || true)"
    grep -q 'watching inbox' <<<"${log}" && break
    if ((SECONDS >= deadline)); then
      issue "kb-worker did not log 'watching inbox' within ${WAIT_S}s of its restart (journalctl --user -u ${WORKER})"
      return 0
    fi
    sleep 2
  done
  # Its startup only: an error its loop handles afterwards (a job, an inbox file) is not the deploy's.
  startup="$(sed '/watching inbox/q' <<<"${log}")"
  if grep -q 'Traceback' <<<"${startup}"; then issue "kb-worker logged a Traceback while starting"; fi
  pid0="$(unit_prop "${WORKER}" MainPID)"
  n0="$(unit_prop "${WORKER}" NRestarts)"
  sleep "${SETTLE_S}"
  pid1="$(unit_prop "${WORKER}" MainPID)"
  n1="$(unit_prop "${WORKER}" NRestarts)"
  if [[ "${pid0}" != "${pid1}" || "${n0}" != "${n1}" || "$(unit_prop "${WORKER}" ActiveState)" != "active" ]]; then
    issue "kb-worker is restarting (pid ${pid0} -> ${pid1}, restarts ${n0} -> ${n1}): journalctl --user -u ${WORKER}"
    return 0
  fi
  log="$(journalctl --user -u "${WORKER}" --since "@${deploy_epoch}" -o cat --no-pager 2>/dev/null || true)"
  # 0,/re/ (not 1,/re/): the ready line may be the first line, and 1,/re/ would then run on.
  late="$(sed '0,/watching inbox/d' <<<"${log}" | grep -c 'Traceback' || true)"
  ((late > 0)) && say "NOTE: kb-worker handled ${late} error(s) with a Traceback since it started (journalctl --user -u ${WORKER})"
  say "kb-worker up (pid ${pid1})"
}

verify_container() { # <service>
  local svc="$1" cid image state running restarts started startup deadline=$((SECONDS + WAIT_S))
  cid="$(compose ps -q "${svc}" 2>/dev/null || true)"
  [[ -n "${cid}" ]] || { issue "${svc} has no container" 1; return 0; }
  image="$(docker inspect -f '{{.Image}}' "${cid}" 2>/dev/null || true)"
  [[ "${image}" == "${NEW_IMAGE}" ]] || { issue "${svc} runs ${image:7:12}, not the image just built (${NEW_IMAGE:7:12})" 1; return 0; }
  while :; do
    state="$(docker inspect -f '{{.State.Running}} {{.RestartCount}} {{.State.StartedAt}}' "${cid}" 2>/dev/null || true)"
    read -r running restarts started <<<"${state}"
    if [[ -n "${started}" ]] && (($(date -d "${started}" +%s) < deploy_epoch)); then
      # Kept, not recreated (its image did not change): its restart count is history.
      [[ "${running}" == "true" ]] || { issue "${svc} is not running" 1; return 0; }
      say "${svc} kept (its image did not change)"
      return 0
    fi
    [[ "${running}" == "true" && "${restarts}" == "0" ]] ||
      { issue "${svc} is not running cleanly (running ${running:-?}, restarts ${restarts:-?})" 1; return 0; }
    # The startup only: a client's error after 'Uvicorn running on' is not the deploy's.
    startup="$(docker logs --since "${started}" "${cid}" 2>&1 | sed '/Uvicorn running on/q' || true)"
    if grep -q 'Traceback' <<<"${startup}"; then
      issue "${svc} logged a Traceback while starting: docker logs --since ${started} ${svc}" 1
      return 0
    fi
    grep -q 'Uvicorn running on' <<<"${startup}" && break
    if ((SECONDS >= deadline)); then
      issue "${svc} did not report 'Uvicorn running on' within ${WAIT_S}s" 1
      return 0
    fi
    sleep 2
  done
  say "${svc} up on kb-app ${NEW_IMAGE:7:12}"
}

expect_code() { # <label> <url> <want> [header]: polls while nothing (or the edge) answers, never on a 4xx
  local code deadline=$((SECONDS + WAIT_S)) args retry='^(000|502|504|530)?$'
  [[ -z "${4:-}" ]] && retry='^(000|502|503|504|530)?$' # public: the tunnel re-attaches to recreated origins
  while :; do
    args=(-s -o /dev/null -w '%{http_code}' --max-time 10)
    [[ -n "${4:-}" ]] && args+=(-H "$4")
    code="$(curl "${args[@]}" "$2" 2>/dev/null || true)"
    if [[ "${code}" == "$3" ]]; then
      say "$1 -> ${code}"
      return 0
    fi
    if [[ "${code}" =~ ${retry} ]] && ((SECONDS < deadline)); then
      sleep 2
      continue
    fi
    if [[ "${code}" == 503 && -n "${4:-}" ]]; then
      issue "$1 answered 503: the container cannot reach kb-db" 1
    else
      issue "$1 answered ${code:-nothing}, want $3" 1
    fi
    return 0
  done
}

verify_worker
for svc in "${SERVICES[@]}"; do verify_container "${svc}"; done
mcp_cid="$(compose ps -q kb-mcp 2>/dev/null || true)"
rest_cid="$(compose ps -q kb-rest 2>/dev/null || true)"
mcp_port="$(container_env "${mcp_cid}" KB_PORT 2>/dev/null || true)"
rest_port="$(container_env "${rest_cid}" KB_REST_PORT 2>/dev/null || true)"
if [[ -n "${mcp_port}" && -n "${rest_port}" ]]; then
  expect_code "kb-mcp reaches kb-db" "http://$(compose port kb-mcp "${mcp_port}")/mcp" 401 "Authorization: Bearer ${PROBE_TOKEN}"
  expect_code "kb-rest reaches kb-db" "http://$(compose port kb-rest "${rest_port}")/api/stats" 401 "Authorization: Bearer ${PROBE_TOKEN}"
  owner="$(docker exec "${rest_cid}" python -c '
import os, urllib.error, urllib.request as u
req = u.Request("http://127.0.0.1:%s/api/stats" % os.environ["KB_REST_PORT"],
                headers={"Authorization": "Bearer " + os.environ["KB_TOKEN"]})
try:
    print(u.urlopen(req, timeout=10).status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception as e:
    print("error", type(e).__name__)
' 2>/dev/null || true)"
  if [[ "${owner}" == 200 ]]; then
    say "owner /api/stats -> 200 (kb_stats answers)"
  else
    issue "the owner's /api/stats answered '${owner:-nothing}' inside kb-rest, want 200" 1
  fi
else
  issue "KB_PORT / KB_REST_PORT unset in the containers" 1
fi
if [[ "$(docker inspect -f '{{.State.Running}}' kb-cloudflared 2>/dev/null || true)" == "true" ]]; then
  pub_mcp="$(container_env "$(compose ps -q kb-mcp-public)" KB_PUBLIC_URL 2>/dev/null || true)"
  pub_rest="$(container_env "${rest_cid}" KB_PUBLIC_REST_URL 2>/dev/null || true)"
  pub_web="$(container_env "$(compose ps -q kb-web)" KB_WEB_PUBLIC_URL 2>/dev/null || true)"
  if [[ -n "${pub_mcp}" && -n "${pub_rest}" && -n "${pub_web}" ]]; then
    expect_code "public /mcp" "${pub_mcp%/}/mcp" 401
    expect_code "public sign-in data" "${pub_mcp%/}/.well-known/oauth-authorization-server" 200
    expect_code "public /api/stats" "${pub_rest%/}/api/stats" 401
    expect_code "public /" "${pub_web%/}/" 302
  else
    issue "kb-cloudflared is running but a public URL is unset in the containers" 1
  fi
else
  say "NOTE: kb-cloudflared is not running (the kill switch?): public endpoints not checked, and it was not started"
fi

note_stale_units # also after a failed check: the new code is live by now
if ((${#ISSUES[@]})); then
  for msg in "${ISSUES[@]}"; do printf 'deploy: FAILED — %s\n' "${msg}" >&2; done
  echo "deploy: the session hooks were not signed: machines get none of their changes until a deploy ends well" >&2
  if ((ROLLBACK)); then
    printf 'deploy: to put the containers back: docker tag %s kb-app:latest && docker compose -p %s -f %s up -d --no-deps %s\n' \
      "${OLD_IMAGE}" "${PROJECT}" "${REPO_DIR}/docker-compose.yml" "${SERVICES[*]}" >&2
  fi
  exit 1
fi
say "deployed $(git rev-parse --short HEAD): kb-worker restarted; ${SERVICES[*]} on kb-app ${NEW_IMAGE:7:12}"
in_rest() { docker exec "${rest_cid}" python -c "from kbcore import hook_release, setup_manifest; $1" 2>/dev/null || true; }
# What kb-rest hands out, and not what lies here by now: somebody may have merged since the build.
hooks="$(in_rest 'print(setup_manifest.version())')"
if [[ ! "${hooks}" =~ ^[0-9a-f]{12}$ ]] || ! "${PYTHON_BIN}" -m kbcli.main hooks release --only "${hooks}"; then
  echo "deploy: the session hooks were NOT signed; everything else is live. Try again: make deploy" >&2
  exit 1
fi
newest="$(in_rest 'print(*[r.version for r in hook_release.releases()][:1])')"
if [[ "${newest}" != "${hooks}" ]]; then
  echo "deploy: the session hooks are signed, but kb-rest does not find the release, so no machine gets it. KB_HOOK_RELEASES in .env must be the folder that docker-compose.yml mounts: ~/kb/hook-releases" >&2
  exit 1
fi
