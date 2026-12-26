#!/usr/bin/env bash
# offsite.sh — encrypted offsite backup transport (PLAN.md §6d).
#
# Subcommands:
#   push <dump.sql.zst>   age-encrypt the dump LOCALLY (recipient =
#                         KB_AGE_RECIPIENT public key), rclone-copy ONLY the
#                         resulting *.age ciphertext to KB_RCLONE_REMOTE, then
#                         prune the remote (see prune_remote below).
#                         The plaintext dump never leaves the box.
#   fetch <dest-dir>      pull the newest kb-*.sql.zst.age from the remote,
#                         decrypt with the KB_AGE_IDENTITY key file, print the
#                         decrypted dump's path on stdout (all logs on stderr).
#   pull <dest-dir>       the dump, the originals and the settings of the newest night
#                         that has all three, as they lie there, still encrypted (no
#                         key is needed); print their paths.
#   space                 print what the account behind the remote holds, as one
#                         line of JSON: total, used, free and trashed bytes, as far
#                         as the remote knows them.
#
# Config comes from .env like backup.sh: KB_OFFSITE_ENABLED, KB_RCLONE_REMOTE,
# KB_AGE_RECIPIENT, KB_OFFSITE_KEEP, KB_AGE_IDENTITY (fetch only; keep the
# private key OFF this box in production). Failures exit nonzero and never
# touch the local backups. Never prints secrets.
#
# Test seams (used by tests/test_offsite_backup.py; harmless in production):
#   KB_AGE_BIN / KB_RCLONE_BIN  override the binaries (stubs when not installed)
#   KB_ENV_FILE                 override the .env path (/dev/null in tests)
set -euo pipefail
umask 077

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${KB_ENV_FILE:-${REPO_DIR}/.env}"

# Pull config from .env without echoing it (secrets live here too).
if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "${ENV_FILE}"
  set +a
fi

# Overlay the WEB-WRITTEN offsite config by strict ALLOWLIST PARSE — never
# `source` it (2026-07-21 security review): only the four known keys, each
# re-validated, so a kb-web-writable file can never inject an executable line.
KB_OFFSITE_CONF="${KB_OFFSITE_CONF:-${HOME}/kb/webconf/offsite.env}"
KB_OFFSITE_CONF="${KB_OFFSITE_CONF/#\~/${HOME}}"
if [[ -f "${KB_OFFSITE_CONF}" ]]; then
  while IFS='=' read -r _k _v; do
    case "${_k}" in
      KB_OFFSITE_ENABLED) [[ "${_v}" =~ ^(true|false|1|0|yes|no)$ ]] && KB_OFFSITE_ENABLED="${_v}" ;;
      KB_RCLONE_REMOTE)   WEB_RCLONE_REMOTE="${_v}" ;;
      KB_AGE_RECIPIENT)   [[ "${_v}" =~ ^age1[0-9a-z]{58}$ ]] && KB_AGE_RECIPIENT="${_v}" ;;
      KB_OFFSITE_KEEP)    KB_OFFSITE_KEEP="${_v}" ;;
    esac
  done < "${KB_OFFSITE_CONF}"
fi
# A web token (including the legacy file) selects the web Drive flow.
KB_RCLONE_CONF_DIR="${KB_RCLONE_CONF_DIR:-${HOME}/kb/webconf/rclone}"
KB_RCLONE_CONF_DIR="${KB_RCLONE_CONF_DIR/#\~/${HOME}}"
WEB_DRIVE=false
if [[ -e "${KB_RCLONE_CONF_DIR}/drive_token.json" || -e "${KB_RCLONE_CONF_DIR}/rclone.conf" ]]; then
  WEB_DRIVE=true
  if [[ -n "${WEB_RCLONE_REMOTE:-}" && "${WEB_RCLONE_REMOTE}" != "gdrive:kb-backups" ]]; then
    echo "offsite: ignoring web-written KB_RCLONE_REMOTE" >&2
  fi
  KB_RCLONE_REMOTE="gdrive:kb-backups"
elif [[ -n "${WEB_RCLONE_REMOTE:-}" && "${WEB_RCLONE_REMOTE}" =~ ^[A-Za-z0-9_-]{1,64}:[A-Za-z0-9._/-]*$ ]]; then
  KB_RCLONE_REMOTE="${WEB_RCLONE_REMOTE}"
fi

KB_OFFSITE_ENABLED="${KB_OFFSITE_ENABLED:-false}"
KB_RCLONE_REMOTE="${KB_RCLONE_REMOTE:-}"
KB_AGE_RECIPIENT="${KB_AGE_RECIPIENT:-}"
KB_OFFSITE_KEEP="${KB_OFFSITE_KEEP-30}"
KB_AGE_IDENTITY="${KB_AGE_IDENTITY:-}"
KB_AGE_IDENTITY="${KB_AGE_IDENTITY/#\~/${HOME}}"   # expand a leading ~
AGE_BIN="${KB_AGE_BIN:-age}"
RCLONE_BIN="${KB_RCLONE_BIN:-rclone}"

# Remote object naming. The DB dump family (matches backup.sh's
# kb-YYYY-MM-DD.sql.zst + .age) is the DEFAULT fetch target so restore-test and
# existing tooling are unchanged. push/prune are ARTIFACT-FAMILY-AWARE: the raw
# archive (kb-raw-YYYY-MM-DD.tar.zst.age) rides the SAME encrypt+push+prune
# path, pruned independently of the dumps so neither family evicts the other.
NAME_RE='^kb-[0-9]{4}-[0-9]{2}-[0-9]{2}\.sql\.zst\.age$'
RAW_RE='^kb-raw-[0-9]{4}-[0-9]{2}-[0-9]{2}\.tar\.zst\.age$'
SETTINGS_RE='^kb-secrets-[0-9]{4}-[0-9]{2}-[0-9]{2}\.tar\.age$'
BACKUP_RE="${NAME_RE}|${RAW_RE}|${SETTINGS_RE}"

# Derive a family regex from an artifact basename by replacing its date with the
# date pattern and anchoring +.age — e.g. kb-2026-07-18.sql.zst -> the dump
# family, kb-raw-2026-07-18.tar.zst -> the raw family. Files of different
# families never match each other, so prune_remote counts each family alone.
family_re_for() {
  local base="${1%.age}"
  if [[ "${base}" =~ ^(.+)-[0-9]{4}-[0-9]{2}-[0-9]{2}(\..+)$ ]]; then
    local prefix="${BASH_REMATCH[1]}" suffix="${BASH_REMATCH[2]}"
    printf '^%s-[0-9]{4}-[0-9]{2}-[0-9]{2}%s\\.age$' \
      "${prefix}" "${suffix//./\\.}"
  else
    die "cannot derive backup family from name: ${base}"
  fi
}

log() { echo "offsite: $*" >&2; }
die() { log "FAIL — $*"; exit 1; }

STAGE=""
cleanup() { if [[ -n "${STAGE}" ]]; then rm -rf "${STAGE}"; fi; }
trap cleanup EXIT

require_tools() {
  command -v "${AGE_BIN}" >/dev/null 2>&1 \
    || die "age not found (install age, or set KB_AGE_BIN)"
  command -v "${RCLONE_BIN}" >/dev/null 2>&1 \
    || die "rclone not found (install rclone, or set KB_RCLONE_BIN)"
}

require_remote_config() {
  [[ -n "${KB_RCLONE_REMOTE}" ]] || die "KB_RCLONE_REMOTE is empty (set it in .env)"
  [[ "${KB_OFFSITE_KEEP}" =~ ^[0-9]{1,3}$ ]] && (( 10#${KB_OFFSITE_KEEP} >= 1 && 10#${KB_OFFSITE_KEEP} <= 365 )) || die "KB_OFFSITE_KEEP must be a whole number from 1 to 365"
  KB_OFFSITE_KEEP=$((10#${KB_OFFSITE_KEEP}))
  if [[ "${WEB_DRIVE}" == true ]]; then
    local host_dir="${KB_HOST_RCLONE_DIR:-${HOME}/kb/offsite-rclone}"
    local oauth_file="${KB_OAUTH_ENV_FILE:-${REPO_DIR}/oauth.env}"
    python3 -I "${REPO_DIR}/scripts/render_drive_config.py" \
      "${KB_RCLONE_CONF_DIR}/drive_token.json" "${KB_RCLONE_CONF_DIR}/rclone.conf" \
      "${oauth_file}" "${host_dir}" || exit 1
    export RCLONE_CONFIG="${host_dir}/rclone.conf"
  fi
}

newest_complete_night() {
  printf '%s\n' "$1" | sort -u |
    sed -nE "/${BACKUP_RE}/s/^[^0-9]*([0-9-]+).*/\\1/p" |
    sort | uniq -c | awk '$1 == 3 { night = $2 } END { print night }'
}

# Keep the newest KB_OFFSITE_KEEP of this family and its file from the newest night
# with all three copies. A run of incomplete nights must leave one night for rescue.
prune_remote() {
  local family_re="${1:-${NAME_RE}}" pushed="$2"
  local listing night other
  listing="$("${RCLONE_BIN}" lsf --files-only "${KB_RCLONE_REMOTE}" | sort -r)" \
    || die "rclone lsf failed during remote prune"
  night="$(newest_complete_night "${listing}")"
  prune_family "${listing}" "${night}" "${family_re}" "${pushed}"
  # The first two uploads may have kept an extra file until this night was complete.
  if [[ -n "${night}" && "${pushed}" == *"-${night}."* && "${pushed}" =~ ${BACKUP_RE} ]]; then
    for other in "${NAME_RE}" "${RAW_RE}" "${SETTINGS_RE}"; do
      [[ "${pushed}" =~ ${other} ]] || prune_family "${listing}" "${night}" "${other}"
    done
  fi
}

prune_family() {
  local listing="$1" night="$2" family_re="$3" pushed="${4:-}" f n=0
  [[ -z "${pushed}" ]] || n=1
  while IFS= read -r f; do
    [[ -n "${f}" ]] || continue
    [[ "${f}" =~ ${family_re} ]] || continue
    [[ "${f}" == "${pushed}" ]] && continue
    if (( n >= KB_OFFSITE_KEEP )) && [[ -z "${night}" || "${f}" != *"-${night}."* ]]; then
      "${RCLONE_BIN}" deletefile "${KB_RCLONE_REMOTE}/${f}" \
        || die "rclone deletefile ${f} failed during remote prune"
      if [[ "${f}" =~ ^kb-secrets-.*\.tar\.age$ ]] && \
          grep -Fxq -- "${f%.tar.age}.members" <<< "${listing}"; then
        "${RCLONE_BIN}" deletefile "${KB_RCLONE_REMOTE}/${f%.tar.age}.members" || die "rclone delete members failed"
      fi
      log "pruned remote ${f}"
    else
      n=$((n + 1))
    fi
  done <<< "${listing}"
  log "remote retention: ${n} object(s) kept (KB_OFFSITE_KEEP=${KB_OFFSITE_KEEP})"
}

cmd_push() {
  local dump="$1"
  # Defense in depth: backup.sh gates on KB_OFFSITE_ENABLED before calling us,
  # but an explicit invocation with the switch off is a loud, safe no-op.
  if [[ ! "${KB_OFFSITE_ENABLED,,}" =~ ^(true|1|yes)$ ]]; then
    log "KB_OFFSITE_ENABLED is not true — skipping offsite push"
    return 0
  fi
  [[ -s "${dump}" ]] || die "dump missing or empty: ${dump}"
  require_remote_config
  command -v "${RCLONE_BIN}" >/dev/null 2>&1 || die "rclone not found"
  if [[ "${dump}" != *.age ]]; then
    [[ -n "${KB_AGE_RECIPIENT}" ]] || die "KB_AGE_RECIPIENT is empty (age public key, set it in .env)"
    command -v "${AGE_BIN}" >/dev/null 2>&1 || die "age not found"
  fi

  local name enc backups
  if [[ "${dump}" == *.age ]]; then
    name="$(basename "${dump}")"
    enc="${dump}"
  else
    backups="${KB_BACKUPS:-$(dirname -- "${dump}")}"
    backups="${backups/#\~/${HOME}}"
    find "${backups}" -mindepth 1 -maxdepth 1 -type d -name '.kb-offsite.??????????' \
      -mmin +1440 -exec rm -rf -- {} +
    STAGE="$(mktemp -d -p "${backups}" .kb-offsite.XXXXXXXXXX)" ||
      die "cannot make a folder in ${backups}"
    name="$(basename "${dump}").age"
    enc="${STAGE}/${name}"
    "${AGE_BIN}" -r "${KB_AGE_RECIPIENT}" -o "${enc}" "${dump}" \
      || die "age encryption failed (local backup is intact)"
    chmod 600 "${enc}"
    [[ -s "${enc}" ]] || die "encrypted artifact is empty (local backup is intact)"
  fi

  "${RCLONE_BIN}" copy "${enc}" "${KB_RCLONE_REMOTE}" \
    || die "rclone copy failed (local backup is intact)"
  if [[ "${name}" =~ ^kb-secrets-.*\.tar\.age$ && -f "${dump%.tar.age}.members" ]]; then
    "${RCLONE_BIN}" copy "${dump%.tar.age}.members" "${KB_RCLONE_REMOTE}" || die "rclone copy members failed"
  fi
  log "pushed ${name} -> ${KB_RCLONE_REMOTE}"

  prune_remote "$(family_re_for "$(basename "${dump}")")" "${name}"
}

cmd_fetch() {
  local dest="$1"
  # Optional family regex — defaults to the DB dump (restore-test path unchanged).
  # Pass 'raw' to fetch the newest raw archive instead.
  local family_re="${NAME_RE}"
  case "${2:-dump}" in
    dump) family_re="${NAME_RE}" ;;
    raw) family_re="${RAW_RE}" ;;
    *) family_re="$2" ;;  # an explicit regex, for forward-compat
  esac
  [[ -d "${dest}" ]] || die "destination directory missing: ${dest}"
  [[ -n "${KB_AGE_IDENTITY}" ]] || die "KB_AGE_IDENTITY is empty (path to the age identity file)"
  [[ -f "${KB_AGE_IDENTITY}" ]] || die "age identity file not found: ${KB_AGE_IDENTITY}"
  require_remote_config
  require_tools

  local listing newest
  listing="$("${RCLONE_BIN}" lsf --files-only "${KB_RCLONE_REMOTE}")" \
    || die "rclone lsf failed for ${KB_RCLONE_REMOTE}"
  newest="$(printf '%s\n' "${listing}" | grep -E "${family_re}" | sort -r | head -1 || true)"
  [[ -n "${newest}" ]] || die "no objects matching ${family_re} on ${KB_RCLONE_REMOTE}"

  "${RCLONE_BIN}" copy "${KB_RCLONE_REMOTE}/${newest}" "${dest}" \
    || die "rclone copy (fetch) failed"
  [[ -s "${dest}/${newest}" ]] || die "fetched object missing or empty"

  local out="${dest}/${newest%.age}"
  "${AGE_BIN}" -d -i "${KB_AGE_IDENTITY}" -o "${out}" "${dest}/${newest}" \
    || die "age decryption failed (wrong identity?)"
  [[ -s "${out}" ]] || die "decrypted dump is empty"
  chmod 600 "${out}"
  log "fetched + decrypted ${newest}"
  printf '%s\n' "${out}"
}

cmd_pull() {
  local dest="$1" listing night name
  [[ -d "${dest}" ]] || die "destination directory missing: ${dest}"
  require_remote_config
  command -v "${RCLONE_BIN}" >/dev/null 2>&1 || die "rclone not found"
  listing="$("${RCLONE_BIN}" lsf --files-only "${KB_RCLONE_REMOTE}")" \
    || die "rclone lsf failed for ${KB_RCLONE_REMOTE}"
  night="$(newest_complete_night "${listing}")"
  [[ -n "${night}" ]] || die "no night has its dump, originals and settings on ${KB_RCLONE_REMOTE}"
  for name in "kb-${night}.sql.zst.age" "kb-raw-${night}.tar.zst.age" "kb-secrets-${night}.tar.age"; do
    "${RCLONE_BIN}" copy "${KB_RCLONE_REMOTE}/${name}" "${dest}" || die "rclone copy (pull) failed"
    [[ -s "${dest}/${name}" ]] || die "fetched object missing or empty"
    log "fetched ${name}"
    printf '%s\n' "${dest}/${name}"
  done
}

cmd_space() {
  require_remote_config
  command -v "${RCLONE_BIN}" >/dev/null 2>&1 || die "rclone not found"
  local about
  # Bounded: the nightly backup waits for this answer, which is no part of the backup.
  about="$(timeout -k 5 60 "${RCLONE_BIN}" about --json "${KB_RCLONE_REMOTE}" | tr -d '[:space:]')" \
    || die "rclone about failed: the free space is not known"
  # An account that holds more than its limit has less than nothing free.
  [[ "${about}" =~ ^\{(\"[a-z]+\":-?[0-9]+,?)+\}$ ]] || die "rclone about gave no numbers"
  printf '%s\n' "${about}"
}

case "${1:-}" in
  push)
    [[ $# -eq 2 ]] || die "usage: offsite.sh push <dump.sql.zst>"
    cmd_push "$2"
    ;;
  fetch)
    [[ $# -ge 2 && $# -le 3 ]] || die "usage: offsite.sh fetch <dest-dir> [dump|raw]"
    cmd_fetch "$2" "${3:-dump}"
    ;;
  pull)
    [[ $# -eq 2 ]] || die "usage: offsite.sh pull <dest-dir>"
    cmd_pull "$2"
    ;;
  space)
    [[ $# -eq 1 ]] || die "usage: offsite.sh space"
    cmd_space
    ;;
  *)
    die "usage: offsite.sh {push <artifact> | fetch <dest-dir> [dump|raw] | pull <dest-dir> | space}"
    ;;
esac
