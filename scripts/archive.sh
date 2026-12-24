#!/usr/bin/env bash
# archive.sh — the long-term backup tier on a local backup disk.
#
# Owner decision 2026-11-29: Google Drive keeps only the newest KB_OFFSITE_KEEP (2)
# nights, and "older checkpoints can be maintained on the server back disks". This
# script is that server-side history. backup.sh calls `store` after the local dump
# in the nightly run and the boot-path (--local-only) run, under a time bound.
#
#   archive.sh store <artifact>...  copy each nightly artifact into KB_ARCHIVE_DIR:
#                                   kb-YYYY-MM-DD.sql.zst (with its .counts sidecar)
#                                   and kb-raw-YYYY-MM-DD.tar.zst. Then catch up any
#                                   local night the archive is missing, and prune.
#   archive.sh prune                apply the retention only.
#
# Every copy is VERIFIED against the disk, not the page cache. The steps are:
#   1. copy to a hidden temp name;
#   2. fdatasync it (`sync -d`; on this host `sync FILE` without -d is uutils and
#      only calls a global sync(), which cannot report a write error);
#   3. drop its cached pages, so the compare re-reads the medium;
#   4. compare it byte-for-byte with the source;
#   5. rename it into place.
# A dump and its sidecar are both staged before either is renamed, so a failure
# never pairs a dump with another night's counts.
#
# Catch-up: a night whose archive copy failed (disk away, full, timed out) is
# picked up by the next `store`. After tonight's artifacts, `store` copies every
# local artifact in KB_BACKUPS that the archive is missing, newest first, from
# the archive's daily window. On a fresh archive it copies every local artifact
# (the first fill). Do that fill by hand, outside backup.sh's time bound:
#   archive.sh store "$KB_BACKUPS"/kb-*.zst
# Each catch-up candidate is decoded first (`zstd -t`):
#   - a corrupt LOCAL night (a failed run's leftover, already paged) is a warning
#     and is never archived;
#   - a failure to WRITE a good night (full or failing archive disk) fails the run
#     after the rest is done, because that night would otherwise age out of the
#     local backups unarchived.
# A name whose date is not a real night (impossible, or later than tomorrow UTC)
# is refused by `store`, ignored by catch-up, and kept by prune without a slot.
#
# Retention, applied to each family separately (dumps and raw archives never
# evict each other):
#   - keep the KB_ARCHIVE_KEEP_DAILY newest nights (default 30);
#   - keep the EARLIEST artifact of each ISO week, for the KB_ARCHIVE_KEEP_WEEKLY
#     newest weeks (default 52);
#   - keep the EARLIEST artifact of every calendar month, FOREVER.
# The rule is "earliest of the week/month", not "the Monday", so a missed night
# never costs a whole week or month. A dump's .counts sidecar lives and dies with
# its dump. Only files in the archive ROOT whose names match the two families are
# ever deleted. Subdirectories (e.g. from-drive/, holding the encrypted copies
# rescued from Drive on 2026-11-29) and every other file are never touched. A file
# whose date cannot be parsed is kept, and takes no daily slot.
#
# Safety: KB_ARCHIVE_MOUNT is REQUIRED whenever KB_ARCHIVE_DIR is set. It must be
# a live mountpoint, and KB_ARCHIVE_DIR must be a subdirectory of it (resolved,
# same device). Otherwise this fails loudly instead of writing gigabytes onto the
# root disk under an empty mountpoint directory. KB_ARCHIVE_DIR may not be
# KB_BACKUPS, whose shorter prune would quietly void the long retention. If
# KB_ARCHIVE_DIR is empty or unset, the tier is off: every command is a logged
# no-op that exits 0.
#
# Config comes from .env, like offsite.sh: KB_ARCHIVE_DIR, KB_ARCHIVE_MOUNT,
# KB_ARCHIVE_KEEP_DAILY, KB_ARCHIVE_KEEP_WEEKLY, KB_BACKUPS. It never prints
# secrets. Test seams: KB_ENV_FILE overrides the env file sourced;
# KB_MOUNTPOINT_BIN overrides the `mountpoint` binary; KB_ARCHIVE_LOCK_WAIT bounds
# the wait for the archive lock (default 1800 s, and backup.sh passes 60).
set -euo pipefail
umask 077

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${KB_ENV_FILE:-${REPO_DIR}/.env}"
if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "${ENV_FILE}"
  set +a
fi

KB_ARCHIVE_DIR="${KB_ARCHIVE_DIR:-}"
KB_ARCHIVE_DIR="${KB_ARCHIVE_DIR/#\~/${HOME}}"   # expand a leading ~
KB_ARCHIVE_MOUNT="${KB_ARCHIVE_MOUNT:-}"
KB_ARCHIVE_MOUNT="${KB_ARCHIVE_MOUNT/#\~/${HOME}}"
KB_ARCHIVE_KEEP_DAILY="${KB_ARCHIVE_KEEP_DAILY:-30}"
KB_ARCHIVE_KEEP_WEEKLY="${KB_ARCHIVE_KEEP_WEEKLY:-52}"
KB_BACKUPS="${KB_BACKUPS:-${HOME}/kb/backups}"
KB_BACKUPS="${KB_BACKUPS/#\~/${HOME}}"
MOUNTPOINT_BIN="${KB_MOUNTPOINT_BIN:-mountpoint}"

DUMP_RE='^kb-[0-9]{4}-[0-9]{2}-[0-9]{2}\.sql\.zst$'
SECRETS_RE='^kb-secrets-[0-9]{4}-[0-9]{2}-[0-9]{2}\.tar\.age$'
RAW_RE='^kb-raw-[0-9]{4}-[0-9]{2}-[0-9]{2}\.tar\.zst$'

log() { echo "archive: $*" >&2; }
die() { log "FAIL — $*"; exit 1; }

# Temp files of the copy in flight, removed on ANY exit that did not rename them.
declare -a INFLIGHT=()
cleanup() { if (( ${#INFLIGHT[@]} > 0 )); then rm -f -- "${INFLIGHT[@]}"; fi; }
trap cleanup EXIT
# timeout(1) signals this shell before it signals cp. With a trap of its own the shell waits for
# cp to end first; else, on a busy machine, cp still wrote its temp file after it was removed.
trap 'exit 143' TERM

# Refuse to run unless the archive is where it is configured to be: a
# subdirectory of the mounted backup disk. Validates the retention knobs too.
require_disk() {
  [[ -n "${KB_ARCHIVE_MOUNT}" ]] \
    || die "KB_ARCHIVE_MOUNT must be set when KB_ARCHIVE_DIR is (the backup disk's mountpoint)"
  [[ "${KB_ARCHIVE_DIR}" == /* ]] || die "KB_ARCHIVE_DIR must be an absolute path (got '${KB_ARCHIVE_DIR}')"
  [[ "${KB_ARCHIVE_MOUNT}" == /* ]] || die "KB_ARCHIVE_MOUNT must be an absolute path (got '${KB_ARCHIVE_MOUNT}')"
  [[ "${KB_ARCHIVE_KEEP_DAILY}" =~ ^[0-9]{1,4}$ ]] || die "KB_ARCHIVE_KEEP_DAILY must be an integer >= 1"
  [[ "${KB_ARCHIVE_KEEP_WEEKLY}" =~ ^[0-9]{1,4}$ ]] || die "KB_ARCHIVE_KEEP_WEEKLY must be an integer >= 0"
  KB_ARCHIVE_KEEP_DAILY=$((10#${KB_ARCHIVE_KEEP_DAILY}))     # base 10: "08" is not octal here
  KB_ARCHIVE_KEEP_WEEKLY=$((10#${KB_ARCHIVE_KEEP_WEEKLY}))
  (( KB_ARCHIVE_KEEP_DAILY >= 1 )) || die "KB_ARCHIVE_KEEP_DAILY must be an integer >= 1"
  # Resolve '..' and symlinks first, so the checks below cannot be fooled by a
  # path that only LOOKS like it is under the mount.
  KB_ARCHIVE_DIR="$(realpath -m -- "${KB_ARCHIVE_DIR}")"
  KB_ARCHIVE_MOUNT="$(realpath -m -- "${KB_ARCHIVE_MOUNT}")"
  "${MOUNTPOINT_BIN}" -q "${KB_ARCHIVE_MOUNT}" \
    || die "${KB_ARCHIVE_MOUNT} is not mounted; refusing to write the archive onto the root disk"
  case "${KB_ARCHIVE_DIR}" in
    "${KB_ARCHIVE_MOUNT%/}"/?*) ;;
    *) die "KB_ARCHIVE_DIR (${KB_ARCHIVE_DIR}) is not a subdirectory of KB_ARCHIVE_MOUNT (${KB_ARCHIVE_MOUNT})" ;;
  esac
  [[ "${KB_ARCHIVE_DIR}" != "$(realpath -m -- "${KB_BACKUPS}")" ]] \
    || die "KB_ARCHIVE_DIR may not be KB_BACKUPS (its 14-daily prune would void the long retention)"
  mkdir -p "${KB_ARCHIVE_DIR}"
  chmod 700 "${KB_ARCHIVE_DIR}"
  [[ "$(stat -c %d "${KB_ARCHIVE_DIR}")" == "$(stat -c %d "${KB_ARCHIVE_MOUNT}")" ]] \
    || die "KB_ARCHIVE_DIR is not on the filesystem mounted at ${KB_ARCHIVE_MOUNT}"
  # One archive writer at a time (a manual `store`/`prune` vs the nightly). This is
  # not backup.sh's lock (backup.sh closes that one for us), so no deadlock.
  exec 8>"${KB_ARCHIVE_DIR}/.archive.lock"
  flock -w "${KB_ARCHIVE_LOCK_WAIT:-1800}" 8 || die "another archive.sh holds ${KB_ARCHIVE_DIR}/.archive.lock"
}

# Copy src to the temp path tmp and prove the bytes are on the archive disk:
# fdatasync, drop the cached pages, then compare by re-reading the medium.
stage_verified() {
  local src="$1" tmp="$2"
  INFLIGHT+=("${tmp}")
  rm -f -- "${tmp}"
  cp -f -- "${src}" "${tmp}" || die "copying $(basename "${src}") failed"
  chmod 600 "${tmp}" || die "chmod of the copy of $(basename "${src}") failed"
  sync -d -- "${tmp}" || die "flushing the copy of $(basename "${src}") to disk failed"
  dd if="${tmp}" iflag=nocache count=0 status=none 2>/dev/null || true   # advisory: drop its cache
  cmp -s -- "${src}" "${tmp}" || die "the copy of $(basename "${src}") does not match its source"
}

# A family member's date must be a real calendar date no later than tomorrow
# (UTC). Names that fail this are refused by `store` and ignored by catch-up, so
# a bogus or future-dated file can never steer either.
valid_night() {
  local d="$1" parsed
  parsed="$(date -u -d "${d}" +%F 2>/dev/null)" || return 1
  [[ "${parsed}" == "${d}" && ! "${d}" > "$(date -u -d tomorrow +%F)" ]]
}

# The shape of an age file, checked without the private key (it is not on this
# server): the version line, the "--- " MAC line that ends the header, and at
# least a nonce and one sealed chunk (32 bytes) after it. A file cut short in its
# header or before its payload fails; a cut inside the payload needs the key.
age_shape_ok() {
  local f="$1" hdr line off size
  [[ -s "${f}" && "$(head -n 1 -- "${f}")" == "age-encryption.org/v1" ]] || return 1
  hdr="$(LC_ALL=C grep -abm1 '^--- ' -- "${f}")" || return 1
  off="${hdr%%:*}"; line="${hdr#*:}"
  size="$(stat -c %s -- "${f}")" || return 1
  (( size - (off + ${#line} + 1) >= 32 ))
}

# Every step checks its own result: store_catch_up runs this inside `if`, where
# set -e is suspended.
store_one() {
  local src="$1"
  local name dst tmp ctmp=""
  [[ -s "${src}" ]] || die "artifact missing or empty: ${src}"
  name="$(basename "${src}")"
  [[ "${name}" =~ ${DUMP_RE} || "${name}" =~ ${RAW_RE} || "${name}" =~ ${SECRETS_RE} ]] || die "not a backup artifact name: ${name}"
  valid_night "$(date_of "${name}")" || die "not a real night (bad or future date): ${name}"
  dst="${KB_ARCHIVE_DIR}/${name}"
  tmp="${KB_ARCHIVE_DIR}/.${name}.tmp"
  stage_verified "${src}" "${tmp}"
  # The sidecar travels only if it belongs to THIS dump: one older than the dump
  # is left over from an earlier same-date run and would mis-pair.
  if [[ "${name}" =~ ${DUMP_RE} && -s "${src}.counts" && ! "${src}.counts" -ot "${src}" ]]; then
    ctmp="${KB_ARCHIVE_DIR}/.${name}.counts.tmp"
    stage_verified "${src}.counts" "${ctmp}"
  fi
  local msrc="${src%.tar.age}.members" mdst="${dst%.tar.age}.members" mtmp=""
  if [[ "${name}" =~ ${SECRETS_RE} && -f "${msrc}" && ! "${msrc}" -ot "${src}" ]]; then
    mtmp="${KB_ARCHIVE_DIR}/.${name}.members.tmp"
    stage_verified "${msrc}" "${mtmp}"
  fi
  if [[ "${name}" =~ ${SECRETS_RE} ]]; then rm -f -- "${mdst}"; fi
  # Both staged: now swap. The old sidecar goes first, so a crash between the two
  # renames leaves at worst a dump without counts, never a wrong pair.
  rm -f -- "${dst}.counts" || die "removing the old ${name}.counts failed"
  mv -f -- "${tmp}" "${dst}" || die "renaming the copy of ${name} into place failed"
  if [[ -n "${ctmp}" ]]; then
    mv -f -- "${ctmp}" "${dst}.counts" || die "renaming the copy of ${name}.counts into place failed"
  fi
  if [[ -n "${mtmp}" ]]; then mv -f -- "${mtmp}" "${mdst}" || die "renaming members failed"; fi
  INFLIGHT=()
  log "stored ${name} ($(du -h "${dst}" | cut -f1)) in ${KB_ARCHIVE_DIR}"
}

# The YYYY-MM-DD in a family member's name, e.g. kb-raw-2026-11-29.tar.zst -> 2026-11-29.
date_of() {
  local f="$1"
  f="${f#kb-}"
  f="${f#raw-}"
  f="${f#secrets-}"
  printf '%s\n' "${f%%.*}"
}

# The date of the archive's newest REAL night in a family (empty if none).
newest_archived_night() {
  local re="$1" f d
  while IFS= read -r f; do
    [[ -n "${f}" && "${f}" =~ ${re} && -f "${KB_ARCHIVE_DIR}/${f}" ]] || continue
    d="$(date_of "${f}")"
    valid_night "${d}" && { printf '%s\n' "${d}"; return 0; }
  done < <(ls -1A -- "${KB_ARCHIVE_DIR}" | sort -r)
  return 0
}

# Catch-up candidates, as "DATE<TAB>PATH" lines: local artifacts (in KB_BACKUPS)
# that the archive does NOT hold. Computed BEFORE tonight's store. Arguments: the dates of
# tonight's artifacts.
#   - On a family the archive holds no real night of yet (a fresh archive), it is
#     EVERY valid local artifact: the first fill.
#   - Otherwise it is only the daily window that retention keeps after tonight:
#     the KB_ARCHIVE_KEEP_DAILY dates ending at the newer of (archive's newest,
#     tonight). That covers any gap a failed run left, without re-copying a
#     night the retention pruned on purpose. An older local Monday that the
#     archive never got is NOT retried; seed those by hand (`store` takes any
#     number of artifacts).
catch_up_candidates() {
  local re f d newest floor t
  [[ -d "${KB_BACKUPS}" ]] || return 0
  for re in "${DUMP_RE}" "${RAW_RE}" "${SECRETS_RE}"; do
    newest="$(newest_archived_night "${re}")"
    floor=""
    if [[ -n "${newest}" ]]; then
      for t in "$@"; do [[ "${t}" > "${newest}" ]] && newest="${t}"; done
      floor="$(date -u -d "${newest} -$((KB_ARCHIVE_KEEP_DAILY - 1)) days" +%F)"
    fi
    while IFS= read -r f; do
      [[ -n "${f}" && "${f}" =~ ${re} && -s "${KB_BACKUPS}/${f}" ]] || continue
      [[ -e "${KB_ARCHIVE_DIR}/${f}" ]] && continue
      d="$(date_of "${f}")"
      valid_night "${d}" || continue
      [[ -z "${floor}" || ! "${d}" < "${floor}" ]] && printf '%s\t%s\n' "${d}" "${KB_BACKUPS}/${f}"
    done < <(ls -1A -- "${KB_BACKUPS}" | sort -r)
  done
}

# Store one catch-up candidate without stopping the loop:
#   - The candidate is decoded end to end first. A LOCAL night that fails (left by
#     a run whose integrity gate already failed and paged) is a WARNING and is
#     never archived: return 1.
#   - Once it decodes cleanly, a failure to write it is an ARCHIVE-side fault
#     (disk full, I/O error, a copy that does not verify, a failed rename). That
#     must page, because the night would otherwise age out of the local backups
#     unarchived: return 2. The caller finishes the other nights and the prune
#     first, then fails the run.
store_catch_up() {
  local src="$1" name
  name="$(basename "${src}")"
  if [[ "${name}" =~ ${SECRETS_RE} ]]; then
    age_shape_ok "${src}" || { log "WARNING — catch-up skipped ${name}: not a whole age file"; return 1; }
  elif ! zstd -t -q -- "${src}" 2>/dev/null; then
    log "WARNING — catch-up skipped ${name}: it fails the zstd integrity check (a local problem)"
    return 1
  fi
  # The subshell's own INFLIGHT never reaches this shell, and a subshell runs no
  # EXIT trap, so register its temp names HERE: if the time bound's TERM lands
  # mid-copy, this shell's EXIT trap removes them. A subshell has no TERM trap
  # either, and it has to wait for its cp too.
  INFLIGHT=("${KB_ARCHIVE_DIR}/.${name}.tmp" "${KB_ARCHIVE_DIR}/.${name}.counts.tmp" "${KB_ARCHIVE_DIR}/.${name}.members.tmp")
  if ! ( trap 'exit 143' TERM; store_one "${src}" ); then
    rm -f -- "${INFLIGHT[@]}"
    INFLIGHT=()
    log "catch-up could not write ${name} to the archive (see above)"
    return 2
  fi
  INFLIGHT=()
  log "catch-up: stored ${name}, which the archive was missing"
}

prune_family() {
  local re="$1" label="$2"
  local -a newest_first=()
  local f d wk mo
  while IFS= read -r f; do
    [[ -n "${f}" && "${f}" =~ ${re} && -f "${KB_ARCHIVE_DIR}/${f}" ]] && newest_first+=("${f}")
  done < <(ls -1A -- "${KB_ARCHIVE_DIR}" | sort -r)   # dates sort lexically
  (( ${#newest_first[@]} > 0 )) || { log "${label}: nothing archived yet"; return 0; }

  local -A keep=() dated=() first_in_week=() first_in_month=()
  local -a weeks_newest_first=()
  local i n=${#newest_first[@]} daily=0
  # Walk oldest -> newest, so the first file seen in a week/month is its earliest.
  for (( i = n - 1; i >= 0; i-- )); do
    f="${newest_first[i]}"
    d="$(date_of "${f}")"
    if ! valid_night "${d}" || ! wk="$(date -u -d "${d}" +%G-W%V 2>/dev/null)"; then
      keep["${f}"]=1   # not a real night (bad or future date): keep it, no slot
      continue
    fi
    dated["${f}"]=1
    mo="${d:0:7}"
    [[ -n "${first_in_week[${wk}]:-}" ]] || first_in_week["${wk}"]="${f}"
    [[ -n "${first_in_month[${mo}]:-}" ]] || first_in_month["${mo}"]="${f}"
  done
  # daily: the newest N real nights (an unparseable name takes no daily slot)
  for f in "${newest_first[@]}"; do
    (( daily < KB_ARCHIVE_KEEP_DAILY )) || break
    [[ -n "${dated[${f}]:-}" ]] || continue
    keep["${f}"]=1
    daily=$((daily + 1))
  done
  # weekly: the earliest of each of the newest N ISO weeks (%G-W%V sorts lexically)
  if (( ${#first_in_week[@]} > 0 )); then
    mapfile -t weeks_newest_first < <(printf '%s\n' "${!first_in_week[@]}" | sort -r)
  fi
  for (( i = 0; i < ${#weeks_newest_first[@]} && i < KB_ARCHIVE_KEEP_WEEKLY; i++ )); do
    keep["${first_in_week[${weeks_newest_first[i]}]}"]=1
  done
  # monthly: the earliest of every month, forever
  for mo in "${!first_in_month[@]}"; do keep["${first_in_month[${mo}]}"]=1; done

  local pruned=0
  for f in "${newest_first[@]}"; do
    [[ -n "${keep[${f}]:-}" ]] && continue
    rm -f -- "${KB_ARCHIVE_DIR}/${f}" "${KB_ARCHIVE_DIR}/${f}.counts" "${KB_ARCHIVE_DIR}/${f%.tar.age}.members"
    pruned=$((pruned + 1))
    log "pruned ${f}"
  done
  log "${label}: ${#keep[@]} kept, ${pruned} pruned (${KB_ARCHIVE_KEEP_DAILY} daily + ${KB_ARCHIVE_KEEP_WEEKLY} weekly + monthly forever)"
}

cmd="${1:-}"
(( $# > 0 )) && shift
if [[ -z "${KB_ARCHIVE_DIR}" ]]; then
  log "KB_ARCHIVE_DIR is empty; the archive tier is off"
  exit 0
fi
case "${cmd}" in
  store)
    (( $# >= 1 )) || die "usage: archive.sh store <artifact>..."
    require_disk
    # The archive lock is held, so any temp copy here belongs to a run that died
    # mid-copy. Each can be 1.6 GB.
    find "${KB_ARCHIVE_DIR}" -maxdepth 1 -type f -name '.kb-*.tmp' -delete
    # Work out what the archive is missing BEFORE tonight's store, so a fresh
    # archive gets every local night (see catch_up_candidates).
    tonight=()
    for artifact in "$@"; do tonight+=("$(date_of "$(basename "${artifact}")")"); done
    # Newest night first ACROSS both families (a dump and its raw archive side by
    # side), so a long catch-up cut short by the time bound never starves a family.
    mapfile -t missed < <(catch_up_candidates "${tonight[@]}" | sort -t $'\t' -k1,1r -k2,2 | cut -f2-)
    # Tonight's artifacts first: if the time bound cuts a long catch-up short, the
    # newest night is already safe. A failure here fails the run at once.
    for artifact in "$@"; do store_one "${artifact}"; done
    declare -A done_now=()
    for artifact in "$@"; do done_now["$(basename "${artifact}")"]=1; done
    # Then the nights the archive is missing, newest first.
    skipped=0
    failed=0
    for artifact in "${missed[@]}"; do
      [[ -n "${done_now[$(basename "${artifact}")]:-}" ]] && continue
      rc=0
      store_catch_up "${artifact}" || rc=$?
      case "${rc}" in
        0) ;;
        1) skipped=$((skipped + 1)) ;;
        *) failed=$((failed + 1)) ;;
      esac
    done
    if (( skipped > 0 )); then
      log "WARNING — ${skipped} older local night(s) are corrupt and were not archived"
    fi
    prune_family "${DUMP_RE}" "dumps"
    prune_family "${RAW_RE}" "raw archives"
    prune_family "${SECRETS_RE}" "settings archives"
    (( failed == 0 )) \
      || die "tonight is archived, but ${failed} older night(s) could not be written to the archive"
    ;;
  prune)
    (( $# == 0 )) || die "usage: archive.sh prune"
    require_disk
    prune_family "${DUMP_RE}" "dumps"
    prune_family "${RAW_RE}" "raw archives"
    prune_family "${SECRETS_RE}" "settings archives"
    ;;
  *)
    die "usage: archive.sh {store <artifact>... | prune}"
    ;;
esac
