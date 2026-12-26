#!/usr/bin/env bash
# trial.sh — a running copy of the vault, made from a backup, for one try: `make trial`.
#
#   make trial                                       last night's backup with this code
#   make trial TRIAL_FLAGS="--tree ~/some/branch"    other code, with its migrations
#   make trial TRIAL_FLAGS="--run bash"              and then a shell in the copy
#
# It loads a dump into a throwaway database, unpacks the originals, starts REST, MCP and the web
# page, checks that the copy answers, prints one table, and deletes everything again.
#
# The copy cannot touch the live vault. Its database is a container of its own that has no
# network, and everything else runs in scripts/box.sh, which has none either and does not see the
# live folders. The only ways out are sockets in one folder: the copy's own database and, while no
# nightly pass or backup needs the card, the model server and the reranker.
#
#   --tree DIR       the code: a git work tree (default: this one). Files that git ignores are
#                    left out.
#   --dump FILE      the dump (default: the newest in KB_BACKUPS). What it holds is taken from
#                    FILE.counts or, where that is missing or older, counted in the file.
#   --raw FILE       the originals (default: those of the same date beside the dump)
#   --settings DIR   the folder with .env and eval/golden.yaml (default: this repository). Names
#                    that end in TOKEN, PASSWORD, SECRET, KEY, URL or DIR are not taken over.
#   --no-card        leave the model server alone: search by words only, no search test
#   --night MINUTES  also one short nightly pass (10 to 240). Refused while the real pass or a
#                    backup runs or could begin before it ends, on battery, while a pass waits
#                    for the grid and in the first 15 minutes after boot. A configured power
#                    check must confirm the grid is up.
#   --run COMMAND    after the checks run COMMAND in the copy, with the services up
#   --clean          only remove what a trial that was killed left behind
#
# Exit code: 0 = every check is good, 1 = one is not (or COMMAND failed), 2 = refused, nothing done.
# Every trial adds a line to ~/kb/trial/log.txt: when, commit, backup, minutes until the first
# search was answered, verdict. While it runs, ~/kb/trial/run holds the whole vault in clear text.
#
# KB_TRIAL_DIR is another folder than ~/kb/trial (tests); KB_TRIAL_BEGAN the second from which the
# minutes count (offsite_proof.sh).
set -euo pipefail
umask 077

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
TRIAL_DIR="${KB_TRIAL_DIR:-${HOME}/kb/trial}"
BEGAN="${KB_TRIAL_BEGAN:-$(date +%s)}"
CONT=kb-trial
MARKER=.made-by-trial.sh # only a folder that holds it is ever deleted

say() { echo "trial: $*"; }
refuse() { echo "trial: REFUSED — $*" >&2; exit 2; }
fail() { VERDICT="failed: $*"; echo "trial: FAILED — $*" >&2; exit 1; }

TREE="${REPO_DIR}"; SETTINGS="${REPO_DIR}"; DUMP=""; RAW=""; CARD=1; NIGHT=0; COMMAND=""; CLEAN=0
while (( $# > 0 )); do
  [[ -n "${2:-}" || ! "$1" =~ ^--(tree|dump|raw|settings|night|run)$ ]] || refuse "$1 needs a value"
  case "$1" in
    --tree) TREE="$2"; shift 2 ;;
    --dump) DUMP="$2"; shift 2 ;;
    --raw) RAW="$2"; shift 2 ;;
    --settings) SETTINGS="$2"; shift 2 ;;
    --night) NIGHT="$2"; shift 2 ;;
    --run) COMMAND="$2"; shift 2 ;;
    --no-card) CARD=0; shift ;;
    --clean) CLEAN=1; shift ;;
    --help) sed -n '2,/^set -/{/^set -/d;s/^# \{0,1\}//;p}' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) refuse "unknown argument '$1' (scripts/trial.sh --help)" ;;
  esac
done

# --- what goes away again, now or when an earlier trial was killed ---------------------------------
VERDICT="cut off"; RUNNING=0; SOURCE=""; COMMIT=""; ANSWERED=""

owner() { docker container inspect -f '{{index .Config.Labels "kb.trial"}}' "${CONT}" 2>/dev/null; }

clean_up() { # the container goes by its label, the folder by its marker, and nothing else goes
  local pid
  for pid in $(jobs -p); do kill "${pid}" 2>/dev/null || true; done
  if [[ "$(owner || true)" == "${TRIAL_DIR}" ]]; then docker rm -fv "${CONT}" >/dev/null || true; fi
  if [[ -f "${RUN}/${MARKER}" ]]; then
    # The marker last: a clean-up that is cut off must not leave a folder that nobody may delete.
    find "${RUN}" -mindepth 1 -maxdepth 1 ! -name "${MARKER}" -exec rm -rf -- {} + && rm -rf -- "${RUN}"
  elif [[ -d "${RUN}" ]]; then
    rmdir -- "${RUN}" 2>/dev/null
  fi
}

minutes_until() { awk -v a="${BEGAN}" -v b="$1" 'BEGIN { printf "%.1f", (b - a) / 60 }'; }

finish() {
  local code=$? minutes=-
  trap - EXIT
  trap '' INT TERM HUP
  clean_up || echo "trial: something is left in ${RUN}: scripts/trial.sh --clean" >&2
  if (( RUNNING )); then
    [[ -z "${ANSWERED}" ]] || minutes="$(minutes_until "${ANSWERED}")"
    printf '%s commit=%s source=%s minutes=%s verdict=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      "${COMMIT}" "${SOURCE}" "${minutes}" "${VERDICT}" >> "${TRIAL_DIR}/log.txt"
  fi
  exit "${code}"
}

# --- whatever can be wrong is found before anything is made ----------------------------------------
(( $(id -u) != 0 )) || refuse "run it as the user who owns ~/kb, not as root"
for tool in docker zstd tar awk git flock bwrap setpriv socat; do
  command -v "${tool}" >/dev/null 2>&1 || refuse "${tool} is missing (docs/INSTALL.md, step 8)"
done
mkdir -p -- "${TRIAL_DIR}"
TRIAL_DIR="$(cd "${TRIAL_DIR}" && pwd -P)"
RUN="${TRIAL_DIR}/run"
exec 9>"${TRIAL_DIR}/.lock"
flock -n 9 || refuse "another trial is running"
docker version >/dev/null 2>&1 || refuse "docker does not answer"
if docker container inspect "${CONT}" >/dev/null 2>&1 && [[ "$(owner)" != "${TRIAL_DIR}" ]]; then
  refuse "a container ${CONT} exists that no trial in ${TRIAL_DIR} has made"
fi
clean_up || true
[[ ! -f "${RUN}/${MARKER}" ]] || refuse "${RUN} is left of an earlier trial and cannot be removed"
[[ ! -e "${RUN}" ]] || refuse "${RUN} exists and no trial has made it: move it away"
if (( CLEAN )); then
  say "nothing of an earlier trial is left"
  exit 0
fi

TREE="$(git -C "${TREE}" rev-parse --show-toplevel 2>/dev/null)" || refuse "--tree is not a git work tree"
[[ -f "${TREE}/src/kbcore/migrate.py" ]] || refuse "${TREE} is not the vault's code"
IMAGE="$(awk '/^  db:/ { db = 1 } db && $1 == "image:" { print $2; exit }' "${TREE}/docker-compose.yml")"
[[ -n "${IMAGE}" ]] || refuse "docker-compose.yml in ${TREE} names no database image"
VENV="${TREE}/.venv"
[[ -x "${VENV}/bin/python" ]] || VENV="${REPO_DIR}/.venv"
[[ -x "${VENV}/bin/python" ]] || refuse "there is no Python environment ${VENV}: uv sync"
ENV_FILE="${SETTINGS}/.env"
[[ -f "${ENV_FILE}" ]] || refuse "there is no .env in ${SETTINGS}"

setting() { # <name> <default>: one value of the settings file. The file is read and never run:
  # offsite_proof.sh hands in one that comes from Drive.
  local value
  value="$(sed -n "s/^$1=[\"']\{0,1\}\([^\"'#]*[^\"'# ]\).*/\1/p" "${ENV_FILE}" | tail -n 1)"
  printf '%s' "${value:-$2}"
}

busy() { # says which unit of the night runs; an error when none does
  local unit state
  for unit in kb-consolidate kb-consolidate-boot kb-backup kb-backup-local; do
    state="$(systemctl --user show -p ActiveState --value "${unit}.service" 2>/dev/null || true)"
    [[ "${state}" == inactive || "${state}" == failed ]] || { echo "${unit} is ${state:-unreadable}"; return 0; }
  done
  return 1
}

night_power() {
  # Only the live checkout knows about the UPS, whatever --tree and --settings name.
  local ENV_FILE="${KB_ENV_FILE:-${REPO_DIR}/.env}" state power db
  [[ -f "${ENV_FILE}" ]] || ENV_FILE=/dev/null
  state="${KB_STATE_DIR:-$(setting KB_STATE_DIR "${HOME}/kb/state")}"
  [[ ! -f "${state/#\~/${HOME}}/battery-pause.json" ]] ||
    refuse "the nightly pass is waiting for the grid and may start again at any moment"
  power="$(cd "${REPO_DIR}" &&
    "${PYTHON_BIN:-.venv/bin/python}" -m kbworker.powerguard 2>/dev/null || true)"
  case "${power}" in
    grid) ;;
    battery) refuse "the house is on battery" ;;
    *) db="${KB_POWER_DB-$(setting KB_POWER_DB "")}"
       [[ -z "${db}" ]] || refuse "the source of power is unknown" ;;
  esac
  awk 'NR == 1 { exit ($1 < 900) }' "${KB_TRIAL_UPTIME:-/proc/uptime}" ||
    refuse "wait 15 minutes after the computer starts"
}

if [[ "${NIGHT}" != 0 ]]; then
  [[ "${NIGHT}" =~ ^([1-9][0-9]|1[0-9][0-9]|2[0-3][0-9]|240)$ ]] || refuse "--night takes 10 to 240 minutes"
  (( CARD )) || refuse "--night needs the card"
  ! WHY="$(busy)" || refuse "--night has to wait: ${WHY}"
  night_power
  # trial_checks.py stops a pass that takes more than twice its minutes and ten.
  for timer in kb-backup kb-consolidate; do
    STARTS="$(sed -n 's/^OnCalendar=.* \([0-9:]*\)$/\1/p' "${REPO_DIR}/systemd/${timer}.timer")"
    (( ($(date -d "${STARTS}" +%s) - $(date +%s) + 86400) % 86400 > (2 * NIGHT + 20) * 60 )) ||
      refuse "--night ${NIGHT} could still run at ${STARTS}, when ${timer} starts"
  done
fi

if [[ -z "${DUMP}" ]]; then
  BACKUPS="$(setting KB_BACKUPS "${HOME}/kb/backups")"
  for DUMP in "${BACKUPS/#\~/${HOME}}"/kb-????-??-??.sql.zst; do :; done # the last is the newest
fi
[[ -f "${DUMP}" ]] || refuse "there is no dump ${DUMP}"
full_path() { printf '%s/%s' "$(cd "$(dirname -- "$1")" && pwd -P)" "${1##*/}"; }
DUMP="$(full_path "${DUMP}")"
if [[ -n "${RAW}" ]]; then
  [[ -f "${RAW}" ]] || refuse "there is no file ${RAW}"
  RAW="$(full_path "${RAW}")"
elif [[ "${DUMP##*/}" =~ ^kb-([0-9]{4}-[0-9]{2}-[0-9]{2})\.sql\.zst$ ]]; then
  RAW="${DUMP%/*}/kb-raw-${BASH_REMATCH[1]}.tar.zst"
  [[ -f "${RAW}" ]] || RAW=""
fi
BYTES="$(stat -Lc %s -- "${DUMP}")"
FREE="$(df -B1 --output=avail -- "${TRIAL_DIR}" | tail -n 1)"
(( FREE >= BYTES * 10 )) || refuse "a trial needs $((BYTES / 107374183 + 1)) GB free in ${TRIAL_DIR}"

# --- the copy --------------------------------------------------------------------------------------
COMMIT="$(git -C "${TREE}" rev-parse --short HEAD)"
[[ -z "$(git -C "${TREE}" --no-optional-locks status --porcelain)" ]] || COMMIT+="+changes"
SOURCE="${DUMP%/*}"; SOURCE="${SOURCE##*/}/${DUMP##*/}"; SOURCE="${SOURCE%.sql.zst}"
say "commit ${COMMIT} on ${SOURCE}"
renice -n 10 -p $$ >/dev/null 2>&1 || true # everybody else on this computer comes first
trap finish EXIT
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
RUNNING=1
mkdir -m 700 -- "${RUN}"
: > "${RUN}/${MARKER}"
mkdir -p -- "${RUN}"/{db,sock/db} "${RUN}"/home/kb/{repo,raw,inbox,backups,state,webconf,hook-releases}
# Links, so that a backup that finishes now does not change a file under our hands. To a file on
# another disk only a symbolic one is possible, which zstd does not read by its name.
hold() { ln -L -- "$1" "${RUN}/$2" 2>/dev/null || ln -s -- "$1" "${RUN}/$2"; }
hold "${DUMP}" dump
[[ -z "${RAW}" ]] || hold "${RAW}" raw

counts_beside() { # <file> <its link> <into>: what backup.sh counted, if it counted this very file
  cp -- "$1.counts" "${RUN}/$3" 2>/dev/null && [[ ! "$1" -nt "$1.counts" && "$1" -ef "${RUN}/$2" ]]
}

step() { # a signal ends a step at once this way, and what is left of it does not keep the lock
  "$@" 9>&- &
  wait $!
}

count_dump() { # what the file holds, and that it is whole: psql takes a cut file for a short one
  zstd -dcq < "${RUN}/dump" | awk -f "${REPO_DIR}/scripts/dump_counts.awk" > "${RUN}/counted" &&
    zstd -dcq < "${RUN}/dump" | tail -n 9 | grep '^-- PostgreSQL database dump complete' >/dev/null &&
    mv -- "${RUN}/counted" "${RUN}/expected"
}
COUNTING=""
counts_beside "${DUMP}" dump expected || { count_dump 9>&- & COUNTING=$!; }

say "starting an empty database that has no network"
# It sees the folder of its own socket and not those of the model servers: a dump can hold commands
# for psql, and one that comes from Drive can be a forged one.
docker run -d --name "${CONT}" --label "kb.trial=${TRIAL_DIR}" --network none \
  --user "$(id -u):$(id -g)" --cpu-shares 256 --memory 8g --shm-size 3g \
  --mount "type=bind,source=${RUN}/db,target=/var/lib/postgresql/data" \
  --mount "type=bind,source=${RUN}/sock/db,target=/var/run/postgresql" \
  -e PGDATA=/var/lib/postgresql/data -e POSTGRES_USER=kb -e POSTGRES_DB=kb \
  -e POSTGRES_HOST_AUTH_METHOD=trust \
  "${IMAGE}" postgres -c listen_addresses=127.0.0.1 -c fsync=off -c synchronous_commit=off \
  -c full_page_writes=off -c autovacuum=off -c shared_buffers=1GB -c max_wal_size=8GB \
  -c maintenance_work_mem=2GB -c max_parallel_maintenance_workers=4 >/dev/null ||
  fail "the database container does not start"
# The image first starts a server that listens on the socket only, so a port that answers is the
# real one. It is a port inside the container: nobody outside can reach it.
ready() { docker exec "${CONT}" pg_isready -q -h 127.0.0.1 -U kb -d kb 2>/dev/null; }
for _ in $(seq 1 90); do ready && break; sleep 1; done
ready || { docker logs --tail 5 "${CONT}" >&2 || true; fail "the database does not come up"; }

say "loading $((BYTES / 1048576)) MB, some minutes"
load_dump() {
  zstd -dcq < "${RUN}/dump" |
    docker exec -i "${CONT}" psql -U kb -d kb -q -v ON_ERROR_STOP=1 -f - >/dev/null 2>"${RUN}/errors"
}
step load_dump || { # the lines beside an error can quote a note
  grep -m 3 -E 'ERROR|FATAL' "${RUN}/errors" >&2 || true
  fail "the dump does not load"
}
# A dump holds no statistics.
step docker exec "${CONT}" psql -U kb -d kb -q -c ANALYZE || fail "ANALYZE does not run"
[[ -z "${COUNTING}" ]] || wait "${COUNTING}" || fail "the dump is not whole"

BAD=""
row() { # <verdict> <what> <in the backup> <in the copy>
  printf '  %-24s %12s   %-28s %s\n' "$2" "$3" "$4" "$1" >> "${RUN}/table"
  [[ "$1" != failed ]] || BAD+="${BAD:+, }$2"
}
same() { if [[ -n "$2" && "$2" == "$3" ]]; then row ok "$@"; else row failed "$@"; fi; }
held() { sed -n "s/^$1=//p" "${RUN}/$2"; }

docker exec "${CONT}" psql -U kb -d kb -At -c "SELECT 'items=' || count(*) FROM items
  UNION ALL SELECT 'chunks=' || count(*) FROM chunks
  UNION ALL SELECT 'relations=' || count(*) FROM relations
  UNION ALL SELECT 'chunks_null_embedding=' || count(*) FROM chunks WHERE embedding IS NULL" > "${RUN}/loaded" ||
  fail "the database does not hold the tables of a vault"
same notes "$(held items expected)" "$(held items loaded)"
same "pieces of text" "$(held chunks expected)" "$(held chunks loaded)"
same "links" "$(held relations expected)" "$(held relations loaded)"
same "pieces without a vector" "$(held chunks_null_embedding expected)" "$(held chunks_null_embedding loaded)"

# Upload parts and lock files are scratch: backup.sh does not count them either.
unpack_originals() { zstd -dcq < "${RUN}/raw" | tar -xf - -C "${RUN}/home/kb/raw"; }
list_originals() { zstd -dcq < "${RUN}/raw" | tar -tvf - | grep '^-' | grep -cvE ' \./\.(uploads|session-locks)/' || true; }
if [[ -n "${RAW}" ]]; then
  say "unpacking the originals"
  step unpack_originals || fail "the originals do not unpack"
  counts_beside "${RAW}" raw originals || echo "raw_files=$(list_originals)" > "${RUN}/originals"
  same originals "$(held raw_files originals)" "$(cd "${RUN}/home/kb/raw" &&
    find . \( -path ./.uploads -o -path ./.session-locks \) -prune -o -type f -printf . | wc -c)"
else
  row skipped originals "" "no file of that date"
fi

copy_tree() { # what git knows and what is new, as it lies there now; a deleted file is left out
  (cd "${TREE}" && git ls-files -z --cached --others --exclude-standard |
    while IFS= read -r -d '' file; do
      [[ "${file}" != .env ]] || continue
      [[ ! -e "${file}" && ! -L "${file}" ]] || printf '%s\0' "${file}"
    done | tar --null -T - -cf -) | tar -xf - -C "${RUN}/home/kb/repo"
}
copy_tree
cp -- "${REPO_DIR}/scripts/trial_checks.py" "${RUN}/home/trial_checks.py"
if [[ -f "${SETTINGS}/eval/golden.yaml" ]]; then
  cp -- "${SETTINGS}/eval/golden.yaml" "${RUN}/home/kb/repo/eval/golden.yaml"
fi

if (( CARD )); then ! WHY="$(busy)" || CARD=0; else WHY="--no-card"; fi

forward() { # <setting> <port in the box> <default>: the server that a setting names, as a socket
  local url host
  url="$(setting "$1" "$3")"
  # A name or an address and nothing else: a shell and socat get these words below.
  if (( CARD )) && [[ "${url}" =~ ^http://([A-Za-z0-9._-]+)(:([0-9]+))?(/.*)?$ ]]; then
    host="${BASH_REMATCH[1]}:${BASH_REMATCH[3]:-80}"
    url="http://127.0.0.1:$2${BASH_REMATCH[4]:-}"
    if timeout 3 bash -c "exec 3<>/dev/tcp/${host/:/\/}" 2>/dev/null; then
      setpriv --pdeathsig TERM socat "UNIX-LISTEN:${RUN}/sock/tcp-$2,fork,mode=600" "TCP:${host}" \
        2>"${RUN}/forward-$2.log" >&2 9>&- &
      for _ in $(seq 1 40); do [[ -S "${RUN}/sock/tcp-$2" ]] && break; sleep 0.05; done
      echo "$1=${url}"
      return 0
    fi
    say "nobody answers at the address in $1: left out" >&2
  fi
  echo "$1=${3:+http://127.0.0.1:$2}" # an address where nobody answers, or none
}

{ # these stand over whatever the settings file says
  cat <<EOF
KB_DB_URL=postgresql://kb@/kb?host=/run/kb/db
KB_DB_PASSWORD=
KB_DB_SCHEMA=public
KB_TOKEN=trial-$(od -An -N 24 -tx1 /dev/urandom | tr -d ' \n')
KB_BIND=127.0.0.1
KB_PORT=8321
KB_REST_PORT=8322
KB_WEB_PORT=8323
KB_PUBLIC_ONLY=false
KB_OAUTH_ENABLED=false
GOOGLE_CLIENT_ID=
KB_RAW=~/kb/raw
KB_INBOX=~/kb/inbox
KB_BACKUPS=~/kb/backups
KB_STATE_DIR=~/kb/state
KB_HOOK_RELEASES=~/kb/hook-releases
KB_GIT_REPOS=
KB_POWER_DB=
KB_NOTIFY_URL=
KB_NOTIFY_TOPIC=
KB_OFFSITE_ENABLED=false
EOF
  forward OLLAMA_URL 11434 http://127.0.0.1:11434
  forward KB_EMBED_URL 11435 ""
  forward KB_RERANK_URL 11436 ""
} > "${RUN}/fixed.env"
{
  awk -F= 'FNR == NR { fixed[$1]; next }
    !/^[A-Za-z_][A-Za-z0-9_]*=/ { next }
    toupper($1) !~ /(TOKEN|PASSWORD|SECRET|KEY|URL|DIR)$/ && !(toupper($1) in fixed)' \
    "${RUN}/fixed.env" "${ENV_FILE}"
  cat -- "${RUN}/fixed.env"
} > "${RUN}/trial.env"
mv -T -- "${RUN}/trial.env" "${RUN}/home/kb/repo/.env"

# --- does it answer? ------------------------------------------------------------------------------
box() { # for a subshell: the box takes its place, and so it ends when this script is killed
  # shellcheck disable=SC2016
  exec bash "${REPO_DIR}/scripts/box.sh" --home "${RUN}/home" --sock "${RUN}/sock" --python "${VENV}" -- \
    bash -c 'cd ~/kb/repo && PYTHONPATH="${PWD}/src" exec python ~/trial_checks.py --start "$@"' trial "$@"
}
checks=()
if (( CARD )); then
  checks+=(--compare)
  (( NIGHT == 0 )) || checks+=(--night "${NIGHT}")
fi
say "starting the services and asking the copy"
code=0
step box ${checks[@]+"${checks[@]}"} > "${RUN}/results" || code=$?
while IFS='|' read -r verdict what was now; do
  if [[ "${verdict}" == first-answer ]]; then ANSWERED="${what}"; else row "${verdict}" "${what}" "${was}" "${now}"; fi
done < "${RUN}/results"
(( code == 0 )) || [[ -n "${BAD}" ]] || row failed "the checks" "" "they ended with ${code}"
if (( ! CARD )); then
  row skipped "search test" "" "${WHY}"
  (( NIGHT == 0 )) || row skipped "short night" "" "${WHY}"
fi

printf '\n  %-24s %12s   %-28s\n' "" backup copy
cat -- "${RUN}/table"
echo
cmp -s "${TREE}/uv.lock" "${VENV%/.venv}/uv.lock" ||
  say "NOTE: this code asks for other packages (uv.lock) than the environment it was tried with"
code=0
if [[ -z "${BAD}" ]]; then
  VERDICT=ok
  say "ok, the first search was answered after $(minutes_until "${ANSWERED}") minutes"
else
  VERDICT="failed: ${BAD}"; code=1
  say "NOT ok: ${BAD}. To look for the reason in the copy itself: --run bash"
fi
if [[ -n "${COMMAND}" ]]; then
  say "in the copy: ${COMMAND}"
  (box --run "${COMMAND}") || code=1
fi
exit "${code}"
