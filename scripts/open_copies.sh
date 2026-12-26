#!/usr/bin/env bash
# open_copies.sh — open encrypted backup copies with the owner's recovery key.
#
#   open_copies.sh [--made-for RECIPIENT]... INTO FILE.age...
#
# The key comes on stdin; in a terminal the script asks for it, and nothing is shown. Any text that
# holds it will do: the file that age-keygen wrote, with its comments, with the line ends of Windows.
# Where the settings are made for another key than the dump, both keys come together.
#
# The key goes to age through a pipe and is gone when this script ends. It is never in a file, in an
# argument or in the output, and core files are off. Nor does it get into the swap: where there is
# one, the script runs in a scope that may not use it, and without such a scope it stops before it
# reads the key.
#
# NAME.age becomes INTO/NAME; kb-secrets-DATE.tar.age is unpacked into INTO/settings.
#   --made-for RECIPIENT   a public key that the copies are made for, where the caller knows it.
#                          Without its other half nothing is opened, and with it a copy that does
#                          not open is a damaged one.
#
# Exit code: 0 = all are open, 1 = one is damaged, 2 = refused, 3 = this is not the key for them.
#
# Test seam: KB_CGROUP_DIR is another place than /sys/fs/cgroup.
set -euo pipefail
umask 077
ulimit -c 0

say() { echo "open: $*" >&2; }
refuse() { say "REFUSED — $*"; exit 2; }
not_the_key() { say "NOT THE KEY — $*"; exit 3; }

made_for=()
while [[ "${1:-}" == --made-for ]]; do
  made_for+=("${2:-}")
  shift 2 || refuse "--made-for needs a public key"
done
(( $# >= 2 )) || refuse "usage: open_copies.sh [--made-for RECIPIENT]... INTO FILE.age..."
[[ -d "$1" ]] || refuse "there is no folder $1"
for file in "${@:2}"; do [[ -f "${file}" ]] || refuse "there is no file ${file}"; done
for tool in age age-keygen tar; do
  command -v "${tool}" >/dev/null 2>&1 || refuse "${tool} is missing: sudo apt install age tar"
done

away_from_swap() {
  (( $(wc -l < /proc/swaps) > 1 )) || return 0
  local own
  own="$(sed -n 's/^0:://p' /proc/self/cgroup)"
  [[ "$(cat "${KB_CGROUP_DIR:-/sys/fs/cgroup}${own}/memory.swap.max" 2>/dev/null)" == 0 ]]
}
if ! away_from_swap; then
  [[ -z "${KB_OPEN_IN_SCOPE:-}" ]] || refuse "the scope may still use the swap (no memory controller?)"
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  scope=(systemd-run --user --scope --quiet -p MemorySwapMax=0 --)
  "${scope[@]}" true </dev/null >&2 ||
    refuse "systemd gives no scope without swap. Log in as this user over ssh, or: sudo swapoff -a"
  made=()
  for recipient in ${made_for[@]+"${made_for[@]}"}; do made+=(--made-for "${recipient}"); done
  KB_OPEN_IN_SCOPE=1 exec "${scope[@]}" bash "${BASH_SOURCE[0]}" ${made[@]+"${made[@]}"} "$@"
fi

# --- the key ---------------------------------------------------------------------------------------
in_text() { LC_ALL=C grep -aoE 'AGE-SECRET-KEY-1[0-9A-Z]{58}' || true; }
unset KEY line # inherited names may be exported
if [[ -t 0 ]]; then
  trap 'stty echo' EXIT
  stty -echo
  printf 'Paste the recovery key and press Enter. Nothing is shown: ' >&2
  KEY=""
  while [[ -z "${KEY}" ]] && IFS= read -r line; do KEY="$(printf '%s\n' "${line}" | in_text)"; done
  # The rest of a pasted file, which must not reach the shell that comes after this script.
  while IFS= read -r -t 0.5 line; do KEY+=$'\n'"$(printf '%s\n' "${line}" | in_text)"; done
  echo >&2
else
  KEY="$(in_text)"
fi
[[ -n "${KEY}" ]] || not_the_key "no recovery key came (a line that begins with AGE-SECRET-KEY-1)"
# printf is a part of the shell: nothing of this stands in the list of processes.
key() { printf '%s\n' "${KEY}"; }
public="$(key | age-keygen -y 2>/dev/null)" || not_the_key "a letter of it is wrong"
for recipient in ${made_for[@]+"${made_for[@]}"}; do
  [[ $'\n'"${public}"$'\n' == *$'\n'"${recipient}"$'\n'* ]] ||
    not_the_key "the copies are made for ${recipient:0:10}...${recipient: -6}"
done

# --- the copies ------------------------------------------------------------------------------------
into="$1"
errors="${into}/.errors"
unseal() { key | age -d -i - "$1" 2>>"${errors}"; }
for file in "${@:2}"; do
  name="$(basename -- "${file}" .age)"
  : > "${errors}"
  if [[ "${name}" == kb-secrets-* ]]; then
    mkdir -p -- "${into}/settings"
    # -i: it is several archives in a row
    unseal "${file}" | tar -xif - -C "${into}/settings" 2>>"${errors}"
  else
    unseal "${file}" > "${into}/${name}"
  fi || {
    (( ${#made_for[@]} )) || ! grep -q 'no identity matched' "${errors}" ||
      not_the_key "${name}.age is made for another one"
    grep -m 1 -E '^(age: error|tar): ' "${errors}" >&2 || true
    say "DAMAGED — ${name}.age does not open"
    exit 1
  }
  say "${name} is open"
done
rm -f -- "${errors}"
