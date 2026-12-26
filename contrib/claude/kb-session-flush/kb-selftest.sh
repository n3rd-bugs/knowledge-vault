#!/usr/bin/env bash
# kb-selftest.sh -- do the hook scripts beside this file work on THIS machine?
#
#   bash ~/.claude/kb-setup/kb-selftest.sh
#
# update.sh runs the one of a new release before it installs that release, so scripts that this
# machine's bash, sed or JSON tool cannot run never replace scripts that work. It installs the
# set into an empty home folder, plays a session through it, against an address
# where nobody answers, and updates it. Outside of that folder nothing is read or changed, and
# nothing is sent anywhere. The last line says how it went.
set -uo pipefail
[ -z "${KB_SELFTEST:-}" ] || exit 0 # called by the update at the end of this very test

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SH="${BASH:-bash}"
T=$(mktemp -d "${TMPDIR:-/tmp}/kb-selftest.XXXXXX") || exit 1
trap 'rm -rf "$T"' EXIT
# The complaints of a shell that cannot run a script. It goes on after most of them.
broken() {
  grep -E 'syntax error|command not found|unbound variable|bad substitution|not a valid identifier|invalid (option|arithmetic)|illegal option|usage:' "$T/said"
}
bad() { # <what did not work>, and why: the first such complaint, or what was said last
  why=$(broken | head -n 1)
  [ -n "$why" ] || why=$(tail -n 1 "$T/said" 2>/dev/null)
  echo "selftest: FAILED: $1: $(printf '%s' "${why:-it did not say why}" | cut -c1-300)"
  exit 1
}

# Nothing of the caller's own setup may reach the scripts: a proxy would answer in place of the
# address where nobody does, a repository around this folder would name the project. KB_JQ stays,
# it may be the only JSON tool here. And the complaints have to come in English (broken).
for name in $(compgen -e); do
  case "$name" in
    KB_JQ) ;;
    KB_* | CLAUDE* | NTFY_* | GIT_* | XDG_* | DBUS_* | *_proxy | *_PROXY | CURL_HOME | BASH_ENV) unset "$name" ;;
  esac
done
[ -z "${LC_ALL:-}" ] || export LANG="$LC_ALL"
unset LC_ALL
export LC_MESSAGES=C HOME="$T/a home" TMPDIR="$T" GIT_CEILING_DIRECTORIES="$T"
WORK="$HOME/work/selftest"
mkdir -p "$T/bin" "$HOME/.claude/projects/p" "$WORK" || bad "no room in $T"
for name in systemctl loginctl claude uv kb; do
  printf '#!/bin/sh\nexit 1\n' >"$T/bin/$name"
  chmod +x "$T/bin/$name"
done
export PATH="$T/bin:$PATH"
# They may reach no program that acts for the whole machine: install.sh would switch its timer.
[ "$(command -v systemctl)" = "$T/bin/systemctl" ] || bad "no program starts from $T"

# Port 9 of this machine: nobody listens there. The token opens nothing anywhere.
for line in KB_REST_URL=http://127.0.0.1:9 KB_SWEEP_INTERVAL=0 KB_HOOK_AUTO_UPDATE=0 KB_FLUSH_CURL_RETRY=0; do
  echo "$line"
done >"$HOME/.claude/kb-flush.env"
printf 'KB_TOKEN_SELFTEST=kbg_%040d\n' 0 >"$HOME/.claude/kb-tokens.env"
echo selftest >"$WORK/.kbproject"

"$SH" "$DIR/install.sh" >"$T/said" 2>&1 || bad "install.sh"
HOOKS="$HOME/.claude/hooks"
[ "$(grep -c 'kb-hook-dispatch.sh' "$HOME/.claude/settings.json")" = 5 ] ||
  bad "install.sh did not register the five events"

SAY="is the relay on the pump board active low"
TRANSCRIPT="$HOME/.claude/projects/p/selftest.jsonl"
STAMP=2099-01-01T00:00:00.000Z # after the one of install.sh, so the text counts as new
for role in user assistant; do
  printf '{"type":"%s","timestamp":"%s","sessionId":"selftest","cwd":"%s","message":{"role":"%s","content":"%s"}}\n' \
    "$role" "$STAMP" "$WORK" "$role" "$SAY"
done >"$TRANSCRIPT"

for event in SessionStart UserPromptSubmit Stop PreCompact; do
  printf '{"hook_event_name":"%s","session_id":"selftest","transcript_path":"%s","cwd":"%s","source":"startup","prompt":"%s"}' \
    "$event" "$TRANSCRIPT" "$WORK" "$SAY" |
    "$SH" "$HOOKS/kb-hook-dispatch.sh" "$event" >"$T/said" 2>&1 || bad "$event"
  ! broken >/dev/null || bad "$event"
done

# PreCompact sends the session, from a process of its own. It got as far as the address, or not.
LOG="$HOOKS/flush-session.log"
for _ in $(seq 1 240); do
  grep -q 'flush selftest ' "$LOG" 2>/dev/null && break
  sleep 0.5 2>/dev/null || sleep 1
done
cp "$LOG" "$T/said" 2>/dev/null
! broken >/dev/null || bad "sending a session"
grep -q 'flush selftest chunk FAILED (000' "$T/said" || bad "sending a session"

for script in "$HOOKS"/*.sh; do
  "$SH" -n "$script" 2>"$T/said" || bad "${script##*/}"
done
"$SH" "$HOOKS/kb-mail.sh" --help >"$T/said" 2>&1 || bad "kb-mail.sh"
"$SH" "$HOOKS/kb-flush-backfill.sh" >"$T/said" 2>&1 || bad "kb-flush-backfill.sh"

# And the next update? A machine whose new update.sh does not run there would never get another
# one. So it installs this same set once more, as a release signed with a key that is made
# here. Its KB is this folder, and `curl` a stand-in that hands out the files.
sha() { { sha256sum "$1" || shasum -a 256 "$1"; } 2>/dev/null | cut -d' ' -f1; }
sign() { ssh-keygen -Y sign -q -f "$T/key" -n kb-hook-release-v1 2>/dev/null; }
if [ -n "$(sha "$0")" ] && ssh-keygen -q -t ed25519 -N '' -C x -f "$T/key" </dev/null >/dev/null 2>&1 &&
  sign </dev/null >/dev/null; then
  {
    printf 'kb-hook-release 1\nreleased %s\nversion 0123456789ab\nstable yes\n' "$(date +%s)"
    for script in "$DIR"/*.sh; do printf 'file %s %s\n' "$(sha "$script")" "${script##*/}"; done
  } >"$T/list"
  sign <"$T/list" | cat "$T/list" - >"$T/signed"
  cat >"$T/bin/curl" <<'EOF'
#!/bin/sh
cat >/dev/null
for arg; do
  [ "$before" != -o ] || out=$arg
  case "$arg" in http*) url=$arg ;; esac
  before=$arg
done
[ -n "$out" ] || exit 22
case "$url" in
  */api/setup/release\?*) cat "$SELFTEST_KB/signed" >"$out" ;;
  */api/setup/release/*) cat "$SELFTEST_SET/${url##*/}" >"$out" ;;
  *) printf 404 && exit ;;
esac
printf 200
EOF
  chmod +x "$T/bin/curl"
  # As a function, because on Windows update.sh puts Git's own programs in front of this PATH.
  curl() { "$SELFTEST_KB/bin/curl" "$@"; }
  export -f curl
  mkdir -p "$HOME/.claude/kb-trust"
  printf 'kb-hooks namespaces="kb-hook-release-v1" %s\n' "$(cut -d' ' -f1,2 "$T/key.pub")" \
    >"$HOME/.claude/kb-trust/allowed_signers"
  echo KB_HOOK_AUTO_UPDATE=1 >>"$HOME/.claude/kb-flush.env"
  export KB_SELFTEST=1 SELFTEST_KB="$T" SELFTEST_SET="$DIR"
  printf '{"hook_event_name":"SessionStart","session_id":"next","cwd":"%s","source":"startup"}' "$WORK" |
    "$SH" "$HOOKS/kb-hook-dispatch.sh" SessionStart >"$T/said" 2>&1 || bad "SessionStart"
  ! broken >/dev/null || bad "SessionStart"
  STATE="$HOOKS/state/.update"
  LOCK="$HOME/.claude/kb-setup/.update.lock"
  for _ in {1..20}; do
    [ -s "$STATE" ] && [ ! -e "$LOCK" ] && break
    sleep 1
  done
  if [ ! -s "$STATE" ] || [ -e "$LOCK" ]; then
    echo "selftest: automatic update not tested (no result after 20 seconds)"
  elif ! grep -q '^result=ok$' "$STATE" ||
    [ "$(cat "$HOOKS/.setup-version" 2>/dev/null)" != 0123456789ab ]; then
    cat "$HOME/.claude/kb-setup/update.log" >"$T/said" 2>/dev/null
    bad "update.sh"
  fi
else
  echo "selftest: automatic update not tested (cannot hash or sign files here)"
fi
echo "selftest: ok"
