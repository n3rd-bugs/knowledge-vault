#!/usr/bin/env bash
# offsite_proof.sh — prove with the owner's key that the copy on Drive becomes a vault that answers.
#
# The owner runs it. From the computer that has the recovery key (PowerShell):
#   Get-Content kb-backup-recovery-key.txt | ssh SERVER REPO/scripts/offsite_proof.sh
# or in a terminal on this server: the script asks for the key and shows nothing.
# Never give the key to a chat: chats go into the vault.
#
#   --fetch   only fetch the copies, which needs no key and takes some minutes. A proof within a
#             day then begins with the key.
#   --clean   only take away what was fetched, and what a proof left open that was killed.
#
# It fetches the dump, the originals and the settings of the newest night that has all three, opens
# them with the key (open_copies.sh), makes a throwaway vault from nothing else (trial.sh; it asks
# this server's own model servers), writes the result into restore-drill.json, where the morning
# message finds it, and deletes what it fetched and opened.
#
# Exit code: 0 = proven. 1 = not: a copy does not open or is not complete, or the vault does not
# answer; the morning message has an ALERT. 2 = refused or cut off, 3 = this is not the key:
# nothing is written down, and the fetched copies stay for another try.
#
# While it runs, ~/kb/trial/proof holds the vault and the settings in clear text. KB_TRIAL_DIR is
# another folder than ~/kb/trial, KB_ENV_FILE another file than .env (tests).
set -euo pipefail
umask 077
exec 3<&0 </dev/null # the key waits here, and only open_copies.sh gets it
KB_TRIAL_BEGAN="$(date +%s)"
export KB_TRIAL_BEGAN PATH="${PATH}:${HOME}/.local/bin:/usr/local/bin" # ssh reads no profile

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ENV_FILE="${KB_ENV_FILE:-${REPO_DIR}/.env}"
MARKER=.made-by-offsite_proof.sh # only a folder that holds it is ever deleted

say() { echo "proof: $*"; }
refuse() { echo "proof: REFUSED — $*" >&2; exit 2; }

case "${1:-}" in
  "") ;;
  --fetch) ;;
  --clean) ;;
  *) refuse "unknown argument '$1' (--fetch or --clean)" ;;
esac
[[ -f "${ENV_FILE}" ]] || refuse "there is no ${ENV_FILE}"
# shellcheck disable=SC1090
. "${ENV_FILE}"
STATE_DIR="${KB_STATE_DIR:-${HOME}/kb/state}"

step() { # a signal ends a step at once this way, and nothing but open_copies.sh sees the key
  "$@" 3<&- 9>&- &
  wait $!
}

# It has the tools, docker and the lock of the trials to look at: better now than after the key.
bash "${REPO_DIR}/scripts/trial.sh" --clean 3<&- >/dev/null || refuse "a trial cannot run now"
TRIAL_DIR="$(cd "${KB_TRIAL_DIR:-${HOME}/kb/trial}" && pwd -P)"
PROOF="${TRIAL_DIR}/proof"
SEALED="${PROOF}/sealed"
OPEN="${PROOF}/drive"
exec 9>"${TRIAL_DIR}/.proof-lock"
flock -n 9 || refuse "another proof is running"
[[ -f "${PROOF}/${MARKER}" || ! -e "${PROOF}" ]] ||
  refuse "${PROOF} exists and no proof has made it: move it away"

DONE=0
finish() {
  local code=$? pid
  trap - EXIT
  trap '' INT TERM HUP
  for pid in $(jobs -p); do kill "${pid}" 2>/dev/null || true; done
  wait || true
  for _ in 1 2 3 4 5; do # a command that has just lost its shell may still write
    rm -rf -- "${OPEN}" && break
    sleep 1
  done
  # The marker last: what is cut off here must not leave a folder that nobody may delete.
  (( ! DONE )) || { rm -rf -- "${SEALED}" && rm -rf -- "${PROOF}"; }
  exit "${code}"
}
trap finish EXIT
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
mkdir -p -- "${PROOF}"
: > "${PROOF}/${MARKER}"
rm -rf -- "${OPEN}" # of a proof that was killed
if [[ "${1:-}" == --clean ]]; then
  DONE=1 # so the fetched copies go too
  say "nothing of an earlier proof is left"
  exit 0
fi

# --- the copies as they lie on Drive ---------------------------------------------------------------
if [[ -z "$(find "${SEALED}/fetched" -mmin -1440 2>/dev/null)" ]]; then
  rm -rf -- "${SEALED}"
  mkdir -- "${SEALED}"
  say "fetching the newest copies, some minutes"
  step bash "${REPO_DIR}/scripts/offsite.sh" pull "${SEALED}" > "${SEALED}/files" ||
    refuse "the copies did not come"
  mv -- "${SEALED}/files" "${SEALED}/fetched"
fi
{ read -r DUMP && read -r RAW && read -r SETTINGS; } < "${SEALED}/fetched"
NIGHT="${DUMP##*/kb-}"; NIGHT="${NIGHT%.sql.zst.age}"
say "the copies of ${NIGHT} are here, still encrypted"
if [[ "${1:-}" == --fetch ]]; then
  say "now the proof: scripts/offsite_proof.sh with the key, within a day"
  exit 0
fi
BYTES="$(stat -c %s -- "${DUMP}")"
FREE="$(df -B1 --output=avail -- "${TRIAL_DIR}" | tail -n 1)"
(( FREE >= BYTES * 11 )) || refuse "a proof needs $((BYTES * 11 / 1073741824 + 1)) GB free in ${TRIAL_DIR}"

# --- the key ---------------------------------------------------------------------------------------
# What the copies are made for: the web page may write the key of the dump, never of the settings.
WEB="${KB_OFFSITE_CONF:-${HOME}/kb/webconf/offsite.env}"
WEB="$(sed -n 's/^KB_AGE_RECIPIENT=\(age1[0-9a-z]\{58\}\)$/\1/p' "${WEB/#\~/${HOME}}" 2>/dev/null | tail -n 1 || true)"
made_for=()
for recipient in "${WEB:-${KB_AGE_RECIPIENT:-}}" "${KB_SECRETS_RECIPIENT:-}"; do
  [[ -z "${recipient}" ]] || made_for+=(--made-for "${recipient}")
done
mkdir -- "${OPEN}"
code=0
bash "${REPO_DIR}/scripts/open_copies.sh" ${made_for[@]+"${made_for[@]}"} \
  "${OPEN}" "${SETTINGS}" "${DUMP}" "${RAW}" <&3 3<&- 9>&- &
wait $! || code=$?
exec 3<&-
(( code <= 1 )) || exit "${code}"

# --- a vault from nothing else ---------------------------------------------------------------------
whole() { # has the settings copy each file that is older than it, and the stores of the containers?
  set -a
  # shellcheck disable=SC1090
  . "${ENV_FILE}" # as backup.sh sees it
  python3 - "${REPO_DIR}/scripts" "$(dirname "${ENV_FILE}")" "${OPEN}/settings" "${NIGHT}" <<'PY'
import sys
from datetime import UTC, datetime
from pathlib import Path

scripts, home, copy = map(Path, sys.argv[1:4])
sys.path.insert(0, str(scripts))
from settings_bundle import paths, runs

night = datetime.fromisoformat(sys.argv[4]).replace(tzinfo=UTC).timestamp()
due = [
    name for name in paths(home)
    if (home / name).exists() and (home / name).stat().st_mtime < night
]
due += [".env", *["user.db"] * runs("ntfy"), *["fastmcp"] * runs("public")]
missing = sorted({name for name in due if not (copy / name).exists()})
if missing:
    print("proof: the settings copy lacks", *missing, file=sys.stderr)
sys.exit(bool(missing))
PY
}
RESULT=failed; WHOLE=not_checked; SETTINGS_OPEN=failed
if (( code == 0 )); then
  SETTINGS_OPEN=ok
  WHOLE=ok
  (whole) || WHOLE=failed
fi
if [[ "${WHOLE}" == ok ]]; then
  say "the key is not needed any more. Now a vault is made from these three files alone"
  # Whoever can write to Drive can send forged settings. The questions, among them those of the
  # private search test, go to the addresses that stand in this server's own file.
  servers='^(OLLAMA_URL|KB_EMBED_URL|KB_RERANK_URL)='
  { grep -vE "${servers}" "${OPEN}/settings/.env" || true; grep -E "${servers}" "${ENV_FILE}" || true; } > "${OPEN}/env"
  mv -- "${OPEN}/env" "${OPEN}/settings/.env"
  LOG="${TRIAL_DIR}/log.txt"
  before="$(grep -c '' "${LOG}" 2>/dev/null || true)"
  step bash "${REPO_DIR}/scripts/trial.sh" --dump "${OPEN}/kb-${NIGHT}.sql.zst" \
    --raw "${OPEN}/$(basename "${RAW}" .age)" --settings "${OPEN}/settings" || true
  # The number of its lines, not the last one: that one is the same after two trials in one second.
  [[ "$(grep -c '' "${LOG}" 2>/dev/null || true)" != "${before}" ]] || refuse "the trial did not begin"
  verdict="$(tail -n 1 -- "${LOG}")"
  case "${verdict##* verdict=}" in
    ok) RESULT=pass ;;
    "cut off") refuse "the trial was cut off" ;;
  esac
fi

STATE_DIR="${STATE_DIR/#\~/${HOME}}"
mkdir -p -- "${STATE_DIR}"
python3 "${REPO_DIR}/scripts/drill_status.py" "${STATE_DIR}" offsite present "${RESULT}" \
  "kb-${NIGHT}.sql.zst" "${SETTINGS_OPEN}" "${WHOLE}" || refuse "cannot write into ${STATE_DIR}"
DONE=1
if [[ "${RESULT}" == pass ]]; then
  say "PROVEN — the copies of ${NIGHT} on Drive became a vault that answers"
else
  say "NOT PROVEN — see above. The next morning message has an ALERT"
  exit 1
fi
