#!/usr/bin/env bash
# CASE: the turn's stamp, and a push server that never answers
# PINS: turn-start.sh, notify-complete.sh -- the stamp lay in /tmp/claude-turns. Whoever made
#       that folder first owned it, so on a shared machine the other users' pushes lost their
#       duration, and a link in it was written through: ten digits in the place of another
#       user's file. It lies in ~/.claude/hooks/state/turns now, 0700/0600.
# ALSO PINS: notify-complete.sh -- curl's --max-time starts anew with each retry, so 8 s with two
#       retries did not fit the 11 s that the dispatcher gives this script. It was killed, and
#       the `push rc=` line that makes a failing push visible was never written.
. /rig/lib.sh

new_home "turns"
cfg_rest
install_hooks >/dev/null 2>&1
WORK="$HOME/work/proj"
mkdir -p "$WORK"
turn() { # <event>
  "$RIG_JQ" -nc --arg e "$1" --arg c "$WORK" '{hook_event_name:$e,session_id:"s-turn",cwd:$c,prompt:"yes"}' |
    "$HOOKS/kb-hook-dispatch.sh" "$1" >/dev/null 2>&1
}

step "a folder that was waiting in /tmp is not used"
mkdir -m 777 /tmp/claude-turns
echo "ssh-ed25519 a key" >"$HOME/authorized_keys"
ln -s "$HOME/authorized_keys" /tmp/claude-turns/s-turn
turn UserPromptSubmit
assert_eq "ssh-ed25519 a key" "$(cat "$HOME/authorized_keys")" "the file behind the link is untouched"
TURNS="$HOOKS/state/turns"
assert_eq "s-turn" "$(ls -A "$TURNS" 2>/dev/null)" "the stamp is with the hooks' other state"
assert_eq "700 600" "$(stat -c %a "$TURNS" 2>/dev/null) $(stat -c %a "$TURNS/s-turn" 2>/dev/null)" "and private"

step "a push server that takes the request and never answers"
"$RIG_PY" - >/dev/null 2>&1 <<'PY' &
import socket, time
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", 9099))
s.listen(8)
held = []
while True:
    held.append(s.accept())
PY
sleep 1
printf 'NTFY_URL=http://127.0.0.1:9099\nNTFY_TOPIC=rig-topic\nNTFY_MACHINE=rigbox\n' >"$HOME/.claude/notify.env"
printf '%s\n' "$(($(date +%s) - 65))" >"$TURNS/s-turn"
T0=$(date +%s)
turn Stop
TOOK=$(($(date +%s) - T0))
assert_le "$TOOK" 11 "the end of the turn waited ${TOOK}s, inside the slot"
assert_file_contains "$HOOKS/notify.log" "push rc=28" "and the failure is written down"
assert_eq "0" "$(log_count 'hit its 11s budget')" "the script was not killed"
assert_eq "" "$(ls -A "$TURNS")" "the stamp is used up"

step "CONTROL: a push that works carries the duration"
cat >"$HOME/bin/curl" <<'EOS'
#!/usr/bin/env bash
prev=""
for a in "$@"; do [ "$prev" = "-d" ] && printf '%s\n' "$a" >>"$HOME/pushed"; prev="$a"; done
cat >/dev/null
EOS
chmod +x "$HOME/bin/curl"
printf '%s\n' "$(($(date +%s) - 65))" >"$TURNS/s-turn"
turn Stop
assert_contains "$(cat "$HOME/pushed" 2>/dev/null)" "(1m" "65 s ago reads as 1m…s"

finish
