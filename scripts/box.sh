#!/usr/bin/env bash
# box.sh — run one command where the live vault is out of reach.
#
#   scripts/box.sh [--home DIR] [--sock DIR] [--python VENV] -- COMMAND [ARG]...
#
# The command gets a network of its own with nothing but loopback, this computer's programs and
# /etc read-only, an empty /tmp and /run, and none of the caller's variables or open files. The
# live .env, ~/kb, ~/.claude and the Docker socket are not hidden by name: they are not there.
# So no setting and no mistake inside can reach the live database, a live port, the internet or
# the owner's phone.
#
#   --home DIR     the command's home folder, seen at the same path as yours: the only place
#                  where something it writes stays. Without it the home folder is empty, and
#                  gone afterwards.
#   --sock DIR     a folder of Unix sockets, seen read-only at /run/kb: the only way out.
#   --python VENV  a Python environment, read-only at its own path and first in PATH.
#
# Exit code: 2 = refused (no bwrap, a wrong argument), otherwise that of the command.
set -euo pipefail

refuse() { echo "box: $*" >&2; exit 2; }

home_dir=""; sock_dir=""; venv=""
while (( $# > 0 )); do
  case "$1" in
    --home | --sock | --python)
      [[ -d "${2:-}" ]] || refuse "$1 needs a folder that exists"
      case "$1" in
        --home) home_dir="$(readlink -f -- "$2")" ;;
        --sock) sock_dir="$(readlink -f -- "$2")" ;;
        --python) venv="$(readlink -f -- "$2")" ;;
      esac
      shift 2 ;;
    --) shift; break ;;
    *) refuse "unknown argument '$1' (usage: box.sh [--home DIR] [--sock DIR] [--python VENV] -- COMMAND...)" ;;
  esac
done
(( $# > 0 )) || refuse "no command given"
command -v bwrap >/dev/null 2>&1 || refuse "bwrap is missing: sudo apt install bubblewrap"
[[ "${HOME:-}" == /?* ]] || refuse "HOME is not set"
# The live folders lie in the caller's home folder, so neither that nor a folder above it goes in.
own="$(readlink -f -- "${HOME}")/"
for dir in "${home_dir}" "${sock_dir}" "${venv}"; do
  [[ -z "${dir}" || "${own}" != "${dir%/}/"* ]] || refuse "${dir} is, or holds, your own home folder"
done

args=(--unshare-all --die-with-parent --new-session --clearenv --hostname kb-box
  --ro-bind /usr /usr --ro-bind /etc /etc --proc /proc --dev /dev --tmpfs /tmp --tmpfs /run)
for dir in /bin /sbin /lib /lib32 /lib64 /libx32; do # links into /usr, or folders of their own
  if [[ -L "${dir}" ]]; then
    args+=(--symlink "$(readlink -- "${dir}")" "${dir}")
  elif [[ -d "${dir}" ]]; then
    args+=(--ro-bind "${dir}" "${dir}")
  fi
done
if [[ -n "${home_dir}" ]]; then args+=(--bind "${home_dir}" "${HOME}"); else args+=(--tmpfs "${HOME}"); fi
[[ -z "${sock_dir}" ]] || args+=(--ro-bind "${sock_dir}" /run/kb)

path=/usr/local/bin:/usr/bin:/bin
if [[ -n "${venv}" ]]; then
  [[ -x "${venv}/bin/python" && -f "${venv}/pyvenv.cfg" ]] || refuse "${venv} is not a Python environment"
  args+=(--ro-bind "${venv}" "${venv}")
  # The interpreter it was made from can lie anywhere: uv keeps its own in the home folder, and
  # names it once by its version and once by a link to that. Only the program and its library go in:
  # what lies around them can be the home folder itself (~/bin) or everything (/bin).
  base="$(sed -n 's/^home *= *//p' "${venv}/pyvenv.cfg")"
  real="$(readlink -f -- "${venv}/bin/python")"
  for dir in "$(dirname -- "${base:-/usr/bin}")" "$(dirname -- "$(dirname -- "${real}")")"; do
    [[ "${dir}" != / && "${dir}" != /usr && "${dir}" != /usr/* ]] || continue # in the box already
    for part in "${dir}/bin" "${dir}/lib"; do
      [[ ! -d "${part}" ]] || args+=(--ro-bind "${part}" "${part}")
    done
  done
  path="${venv}/bin:${path}"
  args+=(--setenv VIRTUAL_ENV "${venv}")
fi
args+=(--setenv HOME "${HOME}" --setenv PATH "${path}" --setenv LANG C.UTF-8
  --setenv TERM "${TERM:-dumb}" --chdir "${HOME}")

{ # one piece, because bash's own hold on this script is among the files closed here
  for fd in /proc/self/fd/*; do
    fd="${fd##*/}"
    (( fd <= 2 )) || eval "exec ${fd}>&-" # an open folder would be a way out of the box
  done
  exec bwrap "${args[@]}" -- "$@"
}
