#!/usr/bin/env bash
# rescue.sh — bring the vault back on an empty machine, from the copies of one night.
#
#   make rescue DIR=~/restore
#
# DIR holds three files of the same night: kb-DATE.sql.zst.age, kb-raw-DATE.tar.zst.age and
# kb-secrets-DATE.tar.age. The first two may also come from the backup disk, where they lie without
# .age. The script asks for the recovery key (open_copies.sh), puts the settings back, loads the
# database, unpacks the originals, starts the services and asks them. docs/INSTALL.md, chapter 9,
# says what comes before it and after it.
#
# It is for a machine without a vault. It refuses when there is a container kb-db, its volume, an
# .env in this repository or a file in ~/kb/raw, and it loads into an empty database only.
#
# Afterwards nothing is public and nobody is paged: the tunnel, the notices and the copies to Drive
# stay off. Their real lines wait in go-live.env.
#
# When it is cut off, run it again with the same DIR: it goes on where it stopped.
#
# Exit code: 0 = the vault answers, 1 = something failed, 2 = refused, and nothing was changed
# outside DIR, 3 = this is not the key for the copies.
set -euo pipefail
umask 077
BEGAN="$(date +%s)"

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "${REPO_DIR}"
# What this shell has set would stand over the settings that come back: another database, a tunnel.
unset "${!KB_@}" "${!COMPOSE_@}"
export COMPOSE_PROFILES=

say() { echo "rescue: $*"; }
refuse() { echo "rescue: REFUSED — $*" >&2; exit 2; }
fail() { echo "rescue: FAILED — $*" >&2; exit 1; }

# --- whatever can be wrong is found before anything is changed ------------------------------------
[[ $# -eq 1 && -d "$1" ]] || refuse "usage: make rescue DIR=~/restore, the folder with the three copies"
DIR="$(cd "$1" && pwd -P)"
WORK="${DIR}/rescue"  # the opened copies, and how far a rescue came
OPEN="${WORK}/open"
STEPS="${WORK}/steps"
(( $(id -u) != 0 )) || refuse "run it as the user who will own ~/kb, not as root"
for tool in docker make uv zstd tar awk age flock; do
  command -v "${tool}" >/dev/null 2>&1 || refuse "${tool} is missing (docs/INSTALL.md, 9.2)"
done
docker compose -f docker-compose.yml version >/dev/null 2>&1 ||
  refuse "docker compose does not answer"
[[ -x .venv/bin/python ]] || refuse "there is no Python environment: uv sync"
[[ "${HOME}/kb/repo" -ef "${REPO_DIR}" ]] || refuse "${HOME}/kb/repo does not lead to ${REPO_DIR}"

NIGHT="$(printf '%s\n' "${DIR}"/kb-????-??-??.sql.zst "${DIR}"/kb-????-??-??.sql.zst.age |
  sed -n 's|.*/kb-\([0-9-]\{10\}\)\.sql\.zst\(\.age\)\{0,1\}$|\1|p' | sort | tail -n 1)"
[[ -n "${NIGHT}" ]] || refuse "there is no dump in ${DIR}"
SEALED=("${DIR}/kb-secrets-${NIGHT}.tar.age")
[[ -f "${SEALED[0]}" ]] || refuse "${SEALED[0]} is missing: the settings of the same night"
copy() { # <name>: the open file, or what open_copies.sh will make of the sealed one
  if [[ -f "${DIR}/$1" ]]; then
    COPY="${DIR}/$1"
  else
    [[ -f "${DIR}/$1.age" ]] || refuse "${DIR}/$1.age is missing"
    SEALED+=("${DIR}/$1.age")
    COPY="${OPEN}/$1"
  fi
}
copy "kb-${NIGHT}.sql.zst"; DUMP="${COPY}"
copy "kb-raw-${NIGHT}.tar.zst"; RAW="${COPY}"

exec 9<"${REPO_DIR}" # what it starts keeps the lock too, also when this script is gone
flock -n 9 || refuse "another rescue is running"
THIS="${NIGHT} on machine $(cat /etc/machine-id)"
VOLUMES="$(docker volume ls -q)" || refuse "docker does not answer"
vault="$(
  ! docker container inspect kb-db >/dev/null 2>&1 || echo "a container kb-db"
  sed -n 's/^.*kbdata$/the volume &/p' <<<"${VOLUMES}"
  [[ ! -e .env ]] || echo "${REPO_DIR}/.env"
  [[ -z "$(find "${HOME}/kb/raw/" -type f -print -quit 2>/dev/null)" ]] || echo "files in ~/kb/raw"
)"
did() { grep -qxsF -- "$1" "${STEPS}"; }
if [[ -z "${vault}" ]]; then
  known=("${THIS}")
  if did "${THIS}" && did opened; then known+=(opened); fi
  mkdir -p -- "${WORK}"
  printf '%s\n' "${known[@]}" > "${STEPS}"
elif ! did "${THIS}" || ! did settings; then # what is here did not come from this rescue
  refuse "this machine has a vault already: ${vault//$'\n'/, }. For a backup into it: docs/INSTALL.md, 9.3"
elif did finished; then
  refuse "the rescue from ${DIR} is finished"
else
  say "going on where it stopped"
fi
trap 'code=$?; (( code == 0 || code == 2 )) || echo "rescue: stopped. To go on: make rescue DIR=${DIR}" >&2' EXIT

# --- the copies -------------------------------------------------------------------------------------
if ! did opened; then
  say "opening the copies of ${NIGHT}"
  rm -rf -- "${OPEN}"
  mkdir -- "${OPEN}"
  need="$(stat -Lc %s -- "${SEALED[@]}" | awk '{ n += $1 } END { printf "%d", n * 1.1 }')"
  (( $(df -B1 --output=avail -- "${DIR}" | tail -n 1) > need )) || refuse "${DIR} has no room for the opened copies"
  bash scripts/open_copies.sh "${OPEN}" "${SEALED[@]}" || exit
  echo opened >> "${STEPS}"
fi
if ! did looked || [[ ! -f "${WORK}/versions" ]]; then
  say "reading the dump once: is it whole, and what does it hold?"
  : > "${WORK}/paths"
  : > "${WORK}/versions"
  zstd -dcq < "${DUMP}" | # by its name zstd reads no link, and these can lie on another disk
    awk -v "paths=${WORK}/paths" -v "versions=${WORK}/versions" \
      -f scripts/dump_counts.awk -f scripts/dump_paths.awk |
    sed '/^items_max=/d' > "${WORK}/counts" ||
    fail "the dump is not whole"
  # The database holds full paths, and the containers see the originals only below this home folder.
  other="$(awk -v "home=${HOME}/" 'index($0, home) != 1 { n++; path = $0 }
    END { if (n * 2 > NR) print path }' "${WORK}/paths")"
  [[ -z "${other}" ]] || refuse "the originals of this dump lay below ${other%%/kb/raw/*}, not below ${HOME}.
rescue: This machine needs a user whose home folder has the same path as before"
  echo looked >> "${STEPS}"
fi
while IFS= read -r version; do
  case "${version}" in 028_project_guide|029_said_passages) continue ;; esac
  [[ "${version}" != */* && -f "migrations/${version}.sql" ]] ||
    refuse "the copy was made by a newer program. This checkout lacks migration ${version}.
If you trust the copy and it holds master.bundle, these commands bring the checkout up to date.
git fetch $(printf '%q' "${OPEN}/settings/master.bundle") master
git merge --ff-only FETCH_HEAD"
done < "${WORK}/versions"

# --- the settings, without anything that reaches out ------------------------------------------------
if ! did settings; then
  from="${OPEN}/settings"
  [[ -f "${from}/.env" && ! -L "${from}/.env" ]] || refuse "the settings copy holds no .env"
  url="$(sed -n 's/^KB_DB_URL=//p' "${from}/.env" | tail -n 1)"
  [[ -z "${url}" || "${url}" =~ @(127\.0\.0\.1|localhost):5433/kb([\"\'?]|$) ]] ||
    refuse "KB_DB_URL in ${from}/.env names another database than the one that comes back here"
  say "putting the settings back"
  .venv/bin/python scripts/rescue_settings.py "${from}"
  quiet='^(COMPOSE_PROFILES|KB_NOTIFY_URL|KB_OFFSITE_ENABLED)='
  { grep -E "${quiet}" "${from}/.env" || true; } > go-live.env
  {
    grep -vE "${quiet}|^KB_[UG]ID=" "${from}/.env"
    printf '%s\n' "KB_UID=$(id -u)" "KB_GID=$(id -g)" COMPOSE_PROFILES= KB_NOTIFY_URL= KB_OFFSITE_ENABLED=false
  } > .env.rescue
  echo settings >> "${STEPS}" # first, so that an .env without this line is somebody else's
  mv -- .env.rescue .env
fi

# --- the database -----------------------------------------------------------------------------------
mkdir -p -- "${HOME}"/kb/{raw,inbox,backups,state,webconf,cache,hook-releases} # or docker makes them for root
docker compose -f docker-compose.yml up -d --wait db || fail "the database does not start"
sql() { docker exec kb-db psql -U kb -d kb -v ON_ERROR_STOP=1 -At -c "$1"; }
load() { # what is cut off on the way comes to no COMMIT, and leaves an empty database
  { echo 'BEGIN;' && zstd -dcq < "${DUMP}" && echo 'COMMIT;'; } |
    docker exec -i -e PGOPTIONS='-c maintenance_work_mem=2GB -c max_parallel_maintenance_workers=0' \
      kb-db psql -U kb -d kb -q -v ON_ERROR_STOP=1 -f - >/dev/null 2>"${WORK}/errors"
}
if ! did loaded; then
  tables="$(sql "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")" || fail "the database does not answer"
  if [[ "${tables}" == 0 ]]; then
    say "loading $(( $(stat -Lc %s -- "${DUMP}") / 1048576 )) MB, some minutes"
    load || { # the lines beside an error can quote a note
      grep -m 3 -E 'ERROR|FATAL' "${WORK}/errors" >&2 || true
      fail "the dump does not load. The database is still empty"
    }
  fi
  sql "SELECT concat_ws(E'\n', 'items=' || (SELECT count(*) FROM items),
    'chunks=' || (SELECT count(*) FROM chunks), 'relations=' || (SELECT count(*) FROM relations),
    'chunks_null_embedding=' || (SELECT count(*) FROM chunks WHERE embedding IS NULL))" > "${WORK}/loaded" ||
    fail "the database does not hold the tables of a vault"
  cmp -s "${WORK}/counts" "${WORK}/loaded" || {
    paste "${WORK}/counts" "${WORK}/loaded" >&2
    fail "the database (right) does not hold what the dump (left) holds"
  }
  echo loaded >> "${STEPS}"
fi
if ! did migrated; then
  # The ids that were given out after the dump still stand in open sessions and in notes.
  sql "SELECT setval(format('%I.%I', schemaname, sequencename)::regclass, coalesce(last_value, 1) + 1000000)
    FROM pg_sequences WHERE schemaname = 'public'" >/dev/null || fail "the id counters do not move"
  make migrate || fail "a migration does not run"
  sql ANALYZE >/dev/null || fail "ANALYZE does not run" # a dump holds no statistics
  echo migrated >> "${STEPS}"
fi

# --- the originals ----------------------------------------------------------------------------------
if ! did originals; then
  say "unpacking the originals"
  zstd -dcq < "${RAW}" | tar -xf - -C "${HOME}/kb/raw" || fail "the originals do not unpack"
  missing="$(while IFS= read -r path; do [[ -e "${path}" ]] || echo; done < "${WORK}/paths" | wc -l)"
  say "$(( $(wc -l < "${WORK}/paths") - missing )) of $(wc -l < "${WORK}/paths") originals are in their place"
  (( missing * 2 <= $(wc -l < "${WORK}/paths") )) || fail "the originals are not those of this dump"
  echo originals >> "${STEPS}"
fi

# --- does it answer? --------------------------------------------------------------------------------
COMPOSE_FILE=docker-compose.yml make up || fail "the services do not start"
code=0; minutes=-
KB_PORT=8321 KB_REST_PORT=8322 KB_WEB_PORT=8323 .venv/bin/python scripts/trial_checks.py > "${WORK}/results" || code=$?
echo
while IFS='|' read -r verdict what _ now; do
  if [[ "${verdict}" == first-answer ]]; then
    minutes="$(awk -v a="${BEGAN}" -v b="${what}" 'BEGIN { printf "%.1f", (b - a) / 60 }')"
  else
    printf '  %-26s %-28s %s\n' "${what}" "${now}" "${verdict}"
  fi
done < "${WORK}/results"
echo
(( code == 0 )) || fail "the vault does not answer as it should"
echo finished >> "${STEPS}"
say "the vault answers, ${minutes} minutes after the start of this script"
say "nothing is public yet, and nobody is paged. Go on with docs/INSTALL.md, 9.2, step 4"
say "the old server must never start its tunnel or its backup again"
