#!/usr/bin/env bash
# IMAGE: winsim
# CASE: the push at the end of a turn says what came out, and what Claude asks.
# PINS: a local model of the KB writes that (owner 2026-12-25; POST /api/mail/turn,
#       src/kbrest/turn_note.py). It takes seconds that a Stop hook does not have, so
#       notify-complete.sh starts itself again for the note and the push. Claude Code ends the
#       process group of a hook that has returned, and a push that ended with it was lost
#       without a word before. Through the dispatcher:
#         * one push for one turn, the KB asked once, with the project's own key;
#         * it outlives the hook with setsid, and with perl where there is none (a Mac);
#         * on Git Bash (OSTYPE=msys) it detaches with nohup, as the flush hook does;
#         * with neither, with KB_TURN_NOTE=0 (also with the CR of Windows behind it), with the
#           hooks stopped as SKILL.md says and without a KB there is one push as well, and it says
#           who has finished.
#       tests/test_turn_note_push.py has the same scripts at the real endpoint.
. /rig/lib.sh

new_home note
local_stub
cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"
OWN="kbg_turn00000000000000000000000000000000000"
printf 'KB_TOKEN_NOTEREPO=%s\n' "$OWN" >"$HOME/.claude/kb-tokens.env"
install_hooks >/dev/null 2>&1
WORK="$HOME/work/noterepo"
mkdir -p "$WORK"
notify_env() { printf 'NTFY_URL=%s/push\nNTFY_TOPIC=rig\nNTFY_MACHINE=rigbox\n%s' "$STUB" "${1:-}" >"$HOME/.claude/notify.env"; }
notify_env
SAID='The copy failed: "old" is full. Shall I delete the copies from March?'
record_nohup

# As Claude Code does it: the hook leads a process group, which ends when the hook has returned.
cat >"$HOME/fire.py" <<'PY'
import os, signal, subprocess, sys
hook = subprocess.Popen([sys.argv[1], "Stop"], stdin=subprocess.PIPE, start_new_session=True)
hook.communicate(sys.stdin.buffer.read())
if sys.argv[2] == "group":
    try:
        os.killpg(hook.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
PY
ends() { # [group|alone] -> TITLE and TEXT of the push
  stub_reset
  rm -f "$HOME/detach.calls"
  mkdir -p "$HOOKS/state/turns"
  printf '%s\n' "$(($(date +%s) - 65))" >"$HOOKS/state/turns/s-note"
  "$RIG_JQ" -nc --arg c "$WORK" --arg s "$SAID" \
    '{hook_event_name:"Stop",session_id:"s-note",cwd:$c,last_assistant_message:$s}' |
    "$RIG_PY" "$HOME/fire.py" "$HOOKS/kb-hook-dispatch.sh" "${1:-group}"
  local i=0
  while [ "$(stub_count '.transport=="push"')" = 0 ] && [ "$i" -lt 60 ]; do i=$((i + 1)); sleep 0.1; done
  sleep 0.5 # a second one would be a failure
  assert_eq "1" "$(stub_count '.transport=="push"')" "one push"
  TITLE=$(stub_field '.transport=="push"' '.title')
  TEXT=$(stub_field '.transport=="push"' '.text')
}
asked() { stub_count '.path=="/api/mail/turn"'; }
with_note() { # <label>
  assert_eq "Claude asks - noterepo @ rigbox" "$TITLE" "$1: the title says who, and that Claude waits"
  assert_contains "$TEXT" 'The copy failed: the disk "old" is full' "$1: what came out"
  assert_contains "$TEXT" "Asks: Shall I delete the copies from March?" "$1: what Claude asks"
  assert_contains "$TEXT" "1m" "$1: how long it took"
  assert_eq "1" "$(asked)" "$1: the KB was asked once"
}
without() { # <label> <times asked>
  assert_eq "Claude finished - noterepo @ rigbox" "$TITLE" "$1: the title says who"
  assert_not_contains "$TEXT" "The copy" "$1: no note"
  assert_contains "$TEXT" "1m" "$1: how long it took"
  assert_eq "$2" "$(asked)" "$1: the KB was asked $2 times"
}

step "a Mac: no setsid, but perl"
ends
with_note "perl"
assert_eq "$OWN" "$(stub_field '.path=="/api/mail/turn"' '.bearer')" "with the project's own key"
assert_eq "$SAID" "$(stub_field '.path=="/api/mail/turn"' '.said')" "the KB got what Claude said"
assert_file_missing "$HOME/detach.calls" "without nohup"
assert_eq "" "$(ls -A "$HOOKS/state/turn-note")" "nothing of it stays on the machine"
assert_eq "700" "$(stat -c %a "$HOOKS/state/turn-note")" "and its place was private"

step "neither setsid nor perl"
mkdir -p "$HOME/noperl"
for p in /usr/bin/* /bin/*; do [ "${p##*/}" = perl ] || ln -sf "$p" "$HOME/noperl/"; done
RIG_PATH_WAS=$PATH
export PATH="$HOME/bin:$HOME/noperl"
ends
without "no perl" 0
export PATH=$RIG_PATH_WAS

step "Git Bash: nohup"
export OSTYPE=msys
nohup() { echo "nohup $*" >>"$HOME/detach.calls" && command nohup "$@"; }
export -f nohup
ends alone
with_note "nohup"
assert_contains "$(cat "$HOME/detach.calls" 2>/dev/null)" "notify-complete.sh --with-note" "detached with nohup"
unset -f nohup
unset OSTYPE

step "Linux: setsid"
expose_setsid
ends
with_note "setsid"
assert_contains "$(cat "$HOME/detach.calls" 2>/dev/null)" "notify-complete.sh --with-note" "detached with setsid"

step "switched off on this machine"
notify_env $'KB_TURN_NOTE=0\r\n'
ends
without "KB_TURN_NOTE=0" 0
notify_env

step "the hooks are stopped"
mv "$CFG" "$CFG.off"
ends
without "stopped" 0
assert_file_missing "$HOOKS/state/turn-note/down" "and nothing is noted against the KB"
mv "$CFG.off" "$CFG"

step "a KB that is away"
cfg_rest "$RIG_TOKEN" "http://127.0.0.1:9"
ends
without "away" 0
if [ -s "$HOOKS/state/turn-note/down" ]; then pass "noted, so the next turns do not wait"; else fail "nobody noted it"; fi
cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"
ends
without "five minutes" 0
printf '%s\n' "$(($(date +%s) - 301))" >"$HOOKS/state/turn-note/down"
ends
with_note "after five minutes"
assert_file_missing "$HOOKS/state/turn-note/down" "and the mark is gone"

finish
