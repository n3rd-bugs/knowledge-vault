#!/usr/bin/env bash
# backup.sh — nightly pg_dump → zstd, chmod 600, pruned (PLAN.md §9, SEC-4).
#
# Keeps 14 daily + 8 weekly (Monday) dumps. Reads KB_BACKUPS from .env (default
# ~/kb/backups). Never prints secrets. Same-day re-runs overwrite (idempotent-ish).
#
# Offsite (PLAN.md §6d, opt-in): when KB_OFFSITE_ENABLED=true the finished dump
# is age-ENCRYPTED locally and only the ciphertext is pushed via rclone — see
# scripts/offsite.sh. Unset/false keeps this script purely local (no new deps).
#
# Archive tier (owner decision 2026-11-29, opt-in via KB_ARCHIVE_DIR): the nightly
# run and the --local-only boot run copy the new dump and raw archive to a local
# backup disk with long retention (scripts/archive.sh), because Google Drive
# keeps a short history. An archive failure leaves the local backup intact and
# fails the run at the end, after the offsite push has still run.
#
# --no-archive: skip the archive tier. kb-consolidate.service's post-drain backup
# passes it together with --local-only: a failed copy or upload there must not fail
# the drain's unit (OnFailure page, ac_restore.sh standing down). The price is that the
# night's new notes reach the backup disk and the offsite copy with the next 00:30 run.
#
# --local-only (review #8 H10a): do everything above EXCEPT the offsite push.
# The boot path (systemd/kb-backup-local.service) and the post-drain backup pass it: on
# 2026-09-01 the boot catch-up drain waited 2h59m behind the offsite push on
# modem WAN. It is a FLAG, not an env override, on purpose — a unit's
# Environment= is overridden by EnvironmentFile=, and this script re-sources
# .env under `set -a` below, so KB_OFFSITE_ENABLED=false from a unit would be
# silently undone. The flag is parsed AFTER that sourcing.
#
# --accept-fewer: nothing deletes items, chunks, relations or stored originals, so a
# backup that holds fewer of them than the last one has lost some. It is kept as
# *.suspect, and the run fails before it prunes, archives or pushes anything, until one
# run with this flag says that the lower number is right. The post-drain backup fails the
# drain's unit in that case, on purpose: a pass over a damaged database is not resumed.
#
# A leg that a flag skipped, or that a failed run never reached, keeps its last result in
# the status file (scripts/backup_status.py), so this run cannot hide the nightly's copies.
#
# Test seams: KB_ENV_FILE overrides the env file sourced (default: the repo
# .env, as in offsite.sh/ac_restore.sh); KB_BACKUP_LOCK_WAIT bounds the lock
# wait below (default 1800 s).
set -euo pipefail
umask 077

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${KB_ENV_FILE:-${REPO_DIR}/.env}"

unset KB_SECRETS_RECIPIENT
# Pull config from .env without echoing it (secrets live here too).
if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "${ENV_FILE}"
  set +a
fi

# Overlay the WEB-WRITTEN offsite config by strict ALLOWLIST PARSE — never
# `source` it (2026-07-21 security review). kb-web bind-mounts this file and can
# write it, so a malformed/injected line must be pure inert DATA here: we read
# line-by-line, split on the FIRST '=', accept ONLY the four known keys, and
# RE-VALIDATE each value (identical to kbcore.offsite_config.write_config), so no
# newline/metachar/extra-var can ever execute or set anything unexpected.
KB_OFFSITE_CONF="${KB_OFFSITE_CONF:-${HOME}/kb/webconf/offsite.env}"
KB_OFFSITE_CONF="${KB_OFFSITE_CONF/#\~/${HOME}}"
if [[ -f "${KB_OFFSITE_CONF}" ]]; then
  while IFS='=' read -r _k _v; do
    case "${_k}" in
      KB_OFFSITE_ENABLED) [[ "${_v}" =~ ^(true|false|1|0|yes|no)$ ]] && KB_OFFSITE_ENABLED="${_v}" ;;
      KB_RCLONE_REMOTE)   [[ "${_v}" =~ ^[A-Za-z0-9_-]{1,64}:[A-Za-z0-9._/-]*$ ]] && KB_RCLONE_REMOTE="${_v}" ;;
      KB_AGE_RECIPIENT)   [[ "${_v}" =~ ^age1[0-9a-z]{58}$ ]] && KB_AGE_RECIPIENT="${_v}" ;;
      KB_OFFSITE_KEEP)    [[ "${_v}" =~ ^[0-9]{1,3}$ ]] && KB_OFFSITE_KEEP="${_v}" ;;
    esac
  done < "${KB_OFFSITE_CONF}"
fi

# Flags are parsed HERE, after both config sources, so nothing sourced above can
# clobber the decision (see the --local-only header note).
LOCAL_ONLY=0
NO_ARCHIVE=0
ACCEPT_FEWER=0
for arg in "$@"; do
  case "${arg}" in
    --local-only) LOCAL_ONLY=1 ;;
    --no-archive) NO_ARCHIVE=1 ;;
    --accept-fewer) ACCEPT_FEWER=1 ;;
    *) echo "backup.sh: unknown argument '${arg}' (usage: backup.sh [--local-only] [--no-archive] [--accept-fewer])" >&2; exit 2 ;;
  esac
done

# Capture a result even when a later command fails. The helper writes only
# allowlisted telemetry and uses atomic replacements in each destination.
BACKUP_STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
BACKUP_MODE=nightly
(( LOCAL_ONLY == 0 )) || BACKUP_MODE=local-only
(( NO_ARCHIVE == 0 )) || BACKUP_MODE="${BACKUP_MODE}+no-archive"
[[ "${BACKUP_MODE}" != nightly+no-archive ]] || BACKUP_MODE=no-archive
SETTINGS_STATE=unreached; SETTINGS_SECONDS=0 # a run that comes to them without a key says "skipped"
ARCHIVE_STATE=skipped; ARCHIVE_SECONDS=0
OFFSITE_STATE=skipped; OFFSITE_SECONDS=0
SIDECAR_OK=false
SUSPECT=""
OUT=""; RAW_OUT=""; DRIVE_SPACE=""
backup_status() {
  local result=$?
  trap - EXIT
  export BACKUP_STARTED BACKUP_MODE SETTINGS_STATE SETTINGS_SECONDS ARCHIVE_STATE ARCHIVE_SECONDS
  export OFFSITE_STATE OFFSITE_SECONDS SIDECAR_OK SUSPECT OUT RAW_OUT KB_BACKUPS KB_OFFSITE_CONF
  export KB_AGE_RECIPIENT KB_RCLONE_REMOTE KB_RCLONE_CONF_DIR KB_STATE_DIR KB_OFFSITE_ENABLED KB_ARCHIVE_DIR
  export KB_OFFSITE_KEEP KB_DRIVE_ALERT_WEEKS DRIVE_SPACE
  export KB_SECRETS_RECIPIENT="${KB_SECRETS_RECIPIENT:-}"
  python3 "${REPO_DIR}/scripts/backup_status.py" "${result}" || echo "backup.sh: could not write status" >&2
  exit "${result}"
}
trap backup_status EXIT

KB_BACKUPS="${KB_BACKUPS:-${HOME}/kb/backups}"
KB_BACKUPS="${KB_BACKUPS/#\~/${HOME}}"   # expand a leading ~
mkdir -p "${KB_BACKUPS}"

# --- single-writer lock for the LOCAL leg (review #8 H10a) --------------------
# Two instances can overlap at boot: kb-backup-local.service (pulled in by the
# boot guard) and kb-backup.service's Persistent catch-up. Both write
# kb-<date>.sql.zst through the same .tmp, so they must take turns. The lock
# covers ONLY the local leg and is released before the offsite push (below), so
# a boot dump never waits behind a multi-hour WAN push. Bounded: a lock held
# longer than KB_BACKUP_LOCK_WAIT seconds fails the unit (OnFailure= pages)
# instead of piling up silent waiters.
LOCK_FILE="${KB_BACKUPS}/.backup.lock"
exec 9>"${LOCK_FILE}"
if ! flock -w "${KB_BACKUP_LOCK_WAIT:-1800}" 9; then
  echo "backup.sh: FAILED — another backup.sh has held the lock ${LOCK_FILE} for ${KB_BACKUP_LOCK_WAIT:-1800}s" >&2
  exit 1
fi

rm -f -- "${KB_BACKUPS}"/kb-*.tmp # we hold the lock, so these belong to a run that died

STAMP="$(date -u +%F)"
OUT="${KB_BACKUPS}/kb-${STAMP}.sql.zst"

# settle <artifact> <count>...: give a finished .tmp and its .counts.tmp their names, or
# keep it as .suspect when a count is lower than in the family's newest earlier .counts.
# "Earlier" includes this date's own file: the run after the pass and the next 00:30 run
# share a UTC date. A suspect that nobody accepted makes the next run a suspect too: the
# night adds rows, and its higher count would hide the loss.
settle() {
  local out="$1" pre suf base="" f key old new why="" kept=""
  shift
  pre="${out%"${STAMP}"*}"; suf="${out##*"${STAMP}"}"
  for f in "${pre}"????-??-??"${suf}.counts"; do # in date order; a date in the future is skipped
    [[ "${f}" > "${out}.counts" ]] || ! grep -q "^$1=[0-9]" "${f}" 2>/dev/null || base="${f}"
  done
  if [[ "$1" == items ]]; then
    count_dump "${base}"
  fi
  if [[ -n "${base}" ]]; then
    for key in "$@"; do
      old="$(sed -n "s/^${key}=//p" "${base}")"; new="$(sed -n "s/^${key}=//p" "${out}.counts.tmp")"
      (( new >= old )) || why+="${why:+, }${key} ${old} -> ${new}"
      if [[ "${key}" == items && -n "${kept}" ]] && (( kept < old && kept < new )); then
        why+="${why:+, }$((old - kept)) earlier items missing"
      fi
    done
    for f in "${pre}"????-??-??"${suf}.suspect"; do
      [[ -n "${why}" || ! "${f}" -nt "${base}" ]] || why="${f##*/} was never accepted"
    done
  fi
  if [[ -n "${why}" ]] && (( ACCEPT_FEWER == 0 )); then
    SUSPECT+="${SUSPECT:+, }${why}"
    mv -f "${out}.tmp" "${out}.suspect"
    rm -f -- "${out}.counts.tmp"
    return 0
  fi
  [[ -z "${why}" ]] || echo "backup.sh: accepted: ${why}"
  mv -f "${out}.tmp" "${out}"
  mv -f "${out}.counts.tmp" "${out}.counts"
}

# pg_dump runs inside the db container over its local socket (PLAN §9 command).
docker exec kb-db pg_dump -U kb kb | zstd -9 -q -o "${OUT}.tmp" -f
chmod 600 "${OUT}.tmp"

if [[ ! -s "${OUT}.tmp" ]]; then
  echo "backup.sh: FAILED — ${OUT}.tmp is empty" >&2
  exit 1
fi

# Archive INTEGRITY gate (review #5 ops-6): non-emptiness alone lets a
# truncated-but-nonempty dump sit undetected until the monthly restore drill,
# while daily retention is only 14 days. `zstd -t` decodes the whole frame and
# verifies its checksum in seconds; a failure exits nonzero, which fails the
# systemd unit and trips the already-wired OnFailure notifier. Catches
# write-time truncation/corruption only — the monthly drill stays the backstop.
if ! zstd -t -q "${OUT}.tmp"; then
  echo "backup.sh: FAILED — ${OUT}.tmp did not pass the zstd integrity check" >&2
  exit 1
fi

# --- count sidecar (review #6 Wave G): the restore drill's ground truth -------
# The 04:30 drill races the 00:45 drain (~190-280 items/h), so comparing the
# RESTORED counts against the LIVE DB blew the 1% budget on 5 of 8 recent
# nights — a false "backup broken" page waiting to happen. The truth about a
# dump is the dump: one decode pass counts the COPY rows the artifact actually
# carries (items/chunks/relations + chunks with a NULL embedding, which proves
# the vector column round-trips), and restore_test.sh exact-matches against
# THIS file. Counting the artifact cannot race anything.
count_dump() {
  local limit="" counts
  [[ -z "$1" ]] || limit="$(sed -n 's/^items_max=//p' "$1")"
  if ! counts="$(zstd -dc "${OUT}.tmp" |
    awk -f "${REPO_DIR}/scripts/dump_counts.awk" -v limit="${limit}")"; then
    echo "backup.sh: FAILED — could not derive the count sidecar from ${OUT}.tmp" >&2
    exit 1
  fi
  # Only settle needs the count up to the last dump's highest id.
  kept="$(sed -n 's/^items_kept=//p' <<< "${counts}")"
  sed '/^items_kept=/d' <<< "${counts}" > "${OUT}.counts.tmp"
  chmod 600 "${OUT}.counts.tmp"
  echo "backup.sh: sidecar $(tr '\n' ' ' < "${OUT}.counts.tmp")"
}
settle "${OUT}" items chunks relations
[[ -n "${SUSPECT}" ]] || SIDECAR_OK=true

# --- raw archive: the retained ORIGINAL bytes under KB_RAW ---------------------
# The pg_dump above captures the DB (including ingest_queue.content) but NOT the
# content-addressed transcript/doc originals under KB_RAW, which are what
# `kb reprocess` re-runs the extractor over. Without this they live on one disk
# with no backup. Archived as a dated tar.zst so it rides the same retention +
# offsite-encryption path as the dump; a distinct kb-raw-* family so the two
# prune independently (14 daily + 8 weekly each).
KB_RAW="${KB_RAW:-${HOME}/kb/raw}"
KB_RAW="${KB_RAW/#\~/${HOME}}"
RAW_OUT="${KB_BACKUPS}/kb-raw-${STAMP}.tar.zst"
if [[ -d "${KB_RAW}" ]]; then
  # -C so paths are relative to KB_RAW (portable restore); zstd via tar's filter.
  tar -C "${KB_RAW}" -cf - . | zstd -9 -q -o "${RAW_OUT}.tmp" -f || {
    status=$? codes=("${PIPESTATUS[@]}")
    (( codes[0] == 1 && codes[1] == 0 )) || exit "${status}"
    echo "backup.sh: originals changed while tar read them. The next backup takes them." >&2
  }
  chmod 600 "${RAW_OUT}.tmp"
  # Count during the integrity check. The live folder may already hold new originals.
  if ! raw_files="$(zstd -dc "${RAW_OUT}.tmp" |
    tar -tvf - --exclude=./.uploads --exclude=./.session-locks |
    awk '/^[-h]/ { n++ } END { print n+0 }')"; then
    echo "backup.sh: FAILED — could not count the files in ${RAW_OUT}.tmp" >&2
    exit 1
  fi
  printf 'raw_files=%d\n' "${raw_files}" > "${RAW_OUT}.counts.tmp"
  settle "${RAW_OUT}" raw_files
else
  echo "backup.sh: KB_RAW ${KB_RAW} absent — skipping raw archive"
  if (( ACCEPT_FEWER == 0 )) && compgen -G "${KB_BACKUPS}/kb-raw-*.tar.zst.counts" >/dev/null; then
    SUSPECT+="${SUSPECT:+, }KB_RAW is gone"
  fi
  RAW_OUT=""
fi

if [[ -n "${SUSPECT}" ]]; then
  echo "backup.sh: SUSPECT — ${SUSPECT}. The new files are kept as *.suspect in ${KB_BACKUPS};" \
    "nothing was pruned, archived or pushed. Find out what was lost. When the database and the" \
    "originals are as they should be, run scripts/backup.sh --accept-fewer once." >&2
  exit 1
fi

# --- prune: keep the 14 newest daily + the 8 newest Monday dumps -------------
cd "${KB_BACKUPS}"
# A run gets here only when no suspect is open, so an old one was accepted long ago.
find . -maxdepth 1 -type f -name 'kb-*.suspect' -mtime +14 -delete
declare -A keep=()
daily=0
weekly=0
# ls newest-first by filename (dates sort lexically)
while IFS= read -r f; do
  [[ -n "${f}" ]] || continue
  d="${f#kb-}"; d="${d%.sql.zst}"
  [[ "${d}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || continue
  daily=$((daily + 1))
  if (( daily <= 14 )); then keep["${f}"]=1; fi
  if [[ "$(date -u -d "${d}" +%u 2>/dev/null || echo 0)" == "1" ]]; then
    weekly=$((weekly + 1))
    if (( weekly <= 8 )); then keep["${f}"]=1; fi
  fi
done < <(ls -1 kb-*.sql.zst 2>/dev/null | sort -r)

for f in kb-*.sql.zst; do
  [[ -e "${f}" ]] || continue
  # the .counts sidecar lives and dies with its dump
  [[ -n "${keep[${f}]:-}" ]] || rm -f -- "${f}" "${f}.counts"
done

echo "backup.sh: wrote ${OUT} ($(du -h "${OUT}" | cut -f1)); $(ls -1 kb-*.sql.zst | wc -l) dumps retained"

if [[ -n "${RAW_OUT}" ]]; then
  # prune the kb-raw-* family with the SAME 14-daily + 8-weekly rule as dumps
  declare -A rkeep=()
  rdaily=0
  rweekly=0
  while IFS= read -r f; do
    [[ -n "${f}" ]] || continue
    d="${f#kb-raw-}"; d="${d%.tar.zst}"
    [[ "${d}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || continue
    rdaily=$((rdaily + 1))
    if (( rdaily <= 14 )); then rkeep["${f}"]=1; fi
    if [[ "$(date -u -d "${d}" +%u 2>/dev/null || echo 0)" == "1" ]]; then
      rweekly=$((rweekly + 1))
      if (( rweekly <= 8 )); then rkeep["${f}"]=1; fi
    fi
  done < <(ls -1 kb-raw-*.tar.zst 2>/dev/null | sort -r)
  for f in kb-raw-*.tar.zst; do
    [[ -e "${f}" ]] || continue
    [[ -n "${rkeep[${f}]:-}" ]] || rm -f -- "${f}" "${f}.counts"
  done
  echo "backup.sh: wrote ${RAW_OUT} ($(du -h "${RAW_OUT}" | cut -f1)); $(ls -1 kb-raw-*.tar.zst | wc -l) raw archives retained"
fi

# --- settings: allowlisted files and container stores, encrypted -------------
# The settings file holds the configuration, the owner's project groups and the
# credentials, and nothing else backs it up. It is streamed from tar straight into
# age to KB_SECRETS_RECIPIENT, so no plaintext copy is ever written; the private
# key is not on this server. That recipient comes ONLY from .env: kb-web can write
# the offsite settings file (KB_AGE_RECIPIENT there), and the credentials must never
# follow a key it chose (owner 2026-12-22, KB 113459). It is unset above, before
# .env is read, so not even the unit's environment can supply it. A third family, pruned on its own (14 daily + 8
# weekly), stored by archive.sh and pushed as-is by offsite.sh. Restore:
#   age -d -i <identity> kb-secrets-DATE.tar.age | tar -xif - -C <dir>
# A missing recipient or age only warns: the dump above is what must not fail.
settings_start=${SECONDS}
SECRETS_OUT="${KB_BACKUPS}/kb-secrets-${STAMP}.tar.age"
AGE_BIN="${KB_AGE_BIN:-age}"
if [[ ! "${KB_SECRETS_RECIPIENT:-}" =~ ^age1[0-9a-z]{58}$ ]]; then
  SETTINGS_STATE=skipped
  echo "backup.sh: WARNING — KB_SECRETS_RECIPIENT unset or invalid; settings backup skipped" >&2
  SECRETS_OUT=""
elif command -v "${AGE_BIN}" >/dev/null 2>&1; then
  MEMBERS_OUT="${SECRETS_OUT%.tar.age}.members"
  set +e
  python3 "${REPO_DIR}/scripts/settings_bundle.py" "$(dirname "${ENV_FILE}")" "${MEMBERS_OUT}.tmp" | \
    "${AGE_BIN}" -r "${KB_SECRETS_RECIPIENT}" > "${SECRETS_OUT}.tmp"
  bundle_result=("${PIPESTATUS[@]}")
  set -e
  if (( bundle_result[0] <= 2 && bundle_result[0] != 1 && bundle_result[1] == 0 )) && \
      [[ -s "${SECRETS_OUT}.tmp" && -f "${MEMBERS_OUT}.tmp" ]]; then
    chmod 600 "${SECRETS_OUT}.tmp" "${MEMBERS_OUT}.tmp"
    rm -f -- "${MEMBERS_OUT}"
    mv -f "${SECRETS_OUT}.tmp" "${SECRETS_OUT}"
    mv -f "${MEMBERS_OUT}.tmp" "${MEMBERS_OUT}"
    # age closes the copy after the list was written, and archive.sh takes a list that is
    # older than its copy for one of an earlier run.
    touch -r "${SECRETS_OUT}" "${MEMBERS_OUT}"
    SETTINGS_STATE=ok
    (( bundle_result[0] != 2 )) || SETTINGS_STATE=partial
  else
    SETTINGS_STATE=failed
    rm -f -- "${SECRETS_OUT}.tmp" "${MEMBERS_OUT}.tmp"
    echo "backup.sh: WARNING — settings bundle or encryption failed" >&2
    SECRETS_OUT=""
  fi
else
  SETTINGS_STATE=failed
  echo "backup.sh: WARNING — age unavailable" >&2
  SECRETS_OUT=""
fi
SETTINGS_SECONDS=$((SECONDS - settings_start))
declare -A skeep=()
sdaily=0; sweekly=0
while IFS= read -r f; do
  [[ -n "${f}" ]] || continue
  d="${f#kb-secrets-}"; d="${d%.tar.age}"
  # a real date no later than tomorrow, so a stray name can never take a slot
  [[ "$(date -u -d "${d}" +%F 2>/dev/null)" == "${d}" && ! "${d}" > "$(date -u -d tomorrow +%F)" ]] || continue
  sdaily=$((sdaily + 1))
  if (( sdaily <= 14 )); then skeep["${f}"]=1; fi
  if [[ "$(date -u -d "${d}" +%u 2>/dev/null || echo 0)" == "1" ]]; then
    sweekly=$((sweekly + 1))
    if (( sweekly <= 8 )); then skeep["${f}"]=1; fi
  fi
done < <(ls -1 kb-secrets-*.tar.age 2>/dev/null | sort -r)
for f in kb-secrets-*.tar.age; do
  [[ -e "${f}" ]] || continue
  [[ -n "${skeep[${f}]:-}" ]] || rm -f -- "${f}" "${f%.tar.age}.members" \
    || echo "backup.sh: WARNING — could not prune ${f}" >&2
done

# --- archive tier: long-term history on a local backup disk ------------------
# Owner decision 2026-11-29: Google Drive keeps only the newest KB_OFFSITE_KEEP
# (2); the older checkpoints live on a server backup disk. archive.sh copies
# tonight's artifacts there (plus any newer night a failed run missed), verifies
# each copy against the disk, and prunes to 30 daily + 52 weekly + monthly
# forever. It refuses to write when the backup disk is not mounted.
# BOUNDED, because a hung disk must not hold this lock, park the boot drain, or
# block the offsite push:
#   - timeout -k ends the call after KB_ARCHIVE_TIMEOUT seconds (default 900;
#     one night is about 1.7 GB);
#   - archive.sh waits at most 60 s for its own lock;
#   - 9>&- keeps this script's lock fd out of the children, so a writer stuck in
#     the kernel cannot keep the lock after we give up on it.
# It runs while we still hold the lock, so OUT cannot be replaced mid-copy. It is
# off when KB_ARCHIVE_DIR is empty or with --no-archive.
archive_fail=0
if [[ -n "${KB_ARCHIVE_DIR:-}" ]] && (( NO_ARCHIVE == 0 )); then
  ARCHIVE_TIMEOUT="${KB_ARCHIVE_TIMEOUT:-900}"
  if [[ ! "${ARCHIVE_TIMEOUT}" =~ ^[0-9]{1,6}$ ]] || (( 10#${ARCHIVE_TIMEOUT} < 1 )); then
    # 0 would mean "no limit" to timeout(1): never let a typo remove the bound.
    echo "backup.sh: KB_ARCHIVE_TIMEOUT='${ARCHIVE_TIMEOUT}' is not a whole number >= 1; using 900" >&2
    ARCHIVE_TIMEOUT=900
  fi
  leg_start=${SECONDS}
  ARCHIVE_STATE=failed
  KB_ARCHIVE_LOCK_WAIT=60 timeout -k 60 "$((10#${ARCHIVE_TIMEOUT}))" \
    bash "${REPO_DIR}/scripts/archive.sh" store "${OUT}" ${RAW_OUT:+"${RAW_OUT}"} ${SECRETS_OUT:+"${SECRETS_OUT}"} 9>&- &
  archive_pid=$!
  if wait "${archive_pid}"; then
    ARCHIVE_STATE=ok
    echo "backup.sh: archive tier OK in $((SECONDS - leg_start))s"
  else
    echo "backup.sh: local backup OK but the ARCHIVE COPY FAILED after $((SECONDS - leg_start))s;" \
      "the next run catches the missed night up" >&2
    archive_fail=1
  fi
  ARCHIVE_SECONDS=$((SECONDS - leg_start))
  # timeout(1) leads its own process group (pgid = its pid). On this host its -k
  # KILL reaches only its direct child, so sweep the whole group: nothing of the
  # archive call may outlive it holding the archive lock.
  kill -KILL -- "-${archive_pid}" 2>/dev/null || true
fi

# The local leg is complete: release the lock BEFORE the offsite push so a
# concurrent boot-path dump never waits behind the WAN (see the lock note).
flock -u 9
exec 9>&-

if (( LOCAL_ONLY == 1 )); then
  echo "backup.sh: --local-only: offsite push skipped (kb-backup.timer's nightly run pushes offsite)"
  exit "${archive_fail}"
fi

# --- offsite push (PLAN.md §6d) ----------------------------------------------
# Additive: with KB_OFFSITE_ENABLED unset/false nothing below runs and this
# script behaves exactly as before. The local backup above is already complete;
# an offsite failure logs + exits nonzero but never touches the local dumps.
# offsite.sh encrypts LOCALLY with age (recipient KB_AGE_RECIPIENT) and pushes
# ONLY the .age ciphertext to KB_RCLONE_REMOTE — plaintext never leaves the box.
# Each leg logs its wall time (review #8 H10a/H12): the push has no timeout and
# took 2h57m on modem WAN on 2026-09-01, invisible until someone did the sums.
KB_OFFSITE_ENABLED="${KB_OFFSITE_ENABLED:-false}"
if [[ "${KB_OFFSITE_ENABLED,,}" =~ ^(true|1|yes)$ ]]; then
  offsite_fail=0
  OFFSITE_STATE=failed
  offsite_start=${SECONDS}
  leg_start=${SECONDS}
  if bash "${REPO_DIR}/scripts/offsite.sh" push "${OUT}"; then
    echo "backup.sh: offsite push OK (dump) in $((SECONDS - leg_start))s"
  else
    echo "backup.sh: local backup OK but OFFSITE PUSH FAILED for the dump after $((SECONDS - leg_start))s" >&2
    offsite_fail=1
  fi
  if [[ -n "${RAW_OUT}" ]]; then
    leg_start=${SECONDS}
    if bash "${REPO_DIR}/scripts/offsite.sh" push "${RAW_OUT}"; then
      echo "backup.sh: offsite push OK (raw) in $((SECONDS - leg_start))s"
    else
      echo "backup.sh: local backup OK but OFFSITE PUSH FAILED for the raw archive after $((SECONDS - leg_start))s" >&2
      offsite_fail=1
    fi
  fi
  if [[ -n "${SECRETS_OUT}" ]]; then
    leg_start=${SECONDS}
    if bash "${REPO_DIR}/scripts/offsite.sh" push "${SECRETS_OUT}"; then
      echo "backup.sh: offsite push OK (settings) in $((SECONDS - leg_start))s"
    else
      echo "backup.sh: local backup OK but OFFSITE PUSH FAILED for settings after $((SECONDS - leg_start))s" >&2
      offsite_fail=1
    fi
  fi
  OFFSITE_SECONDS=$((SECONDS - offsite_start))
  (( offsite_fail != 0 )) || OFFSITE_STATE=ok
  echo "backup.sh: offsite leg took $((SECONDS - offsite_start))s in total"
  # How much room is left there, for the weekly push and its alert (backup_status.py). It is no
  # part of the backup: when it cannot be read, offsite.sh says so and nothing else changes.
  if [[ "${KB_DRIVE_ALERT_WEEKS:-0}" =~ ^0*[1-9][0-9]*$ ]]; then
    DRIVE_SPACE="$(bash "${REPO_DIR}/scripts/offsite.sh" space)" || DRIVE_SPACE=""
  fi
  (( offsite_fail == 0 )) || exit 1
fi
# An archive failure fails the run (OnFailure pages) only now, so the offsite
# push above still happened.
(( archive_fail == 0 )) || exit 1
