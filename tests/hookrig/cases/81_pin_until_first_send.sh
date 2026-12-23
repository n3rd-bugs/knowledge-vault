#!/usr/bin/env bash
# CASE: the home folder's name is not final for a session before something was sent.
# PINS (flush-session-to-kb.sh kb_pin_open / kb_pin_project; case 30 pins the names themselves):
#   * Claude started in $HOME: the first firing finds no repository and no token for that name,
#     so nothing is sent. The name used to stay for good, although the session then worked in a
#     repository that has a token: no byte of it was ever captured.
#   * now the next firing looks again: the session files under the repository, from byte 0;
#   * after the first send the name never changes: another folder does not split the session;
#   * the sweep finds the repository too, for a session that was killed after it had moved, and
#     books its firing under the new name;
#   * a machine that still carries a shared token which the KB refuses sends from $HOME and gets
#     a 401: nothing was taken (state/<okey>.unsent), so the name stays open there as well;
#   * any other folder without git is a project of its own: it keeps its name when the session
#     then looks into a repository, and is sent once its token is there.
. /rig/lib.sh

new_home pinopen
stub_reset
install_hooks >/dev/null
ST="$HOOKS/state"
PROJ="$HOME/.claude/projects/-home"
mkdir -p "$ST" "$PROJ"
printf '2000-01-01T00:00:00Z\n' >"$ST/.checkpoints-trusted-since"
printf '# REMOTE\nKB_REST_URL=%s\n' "$STUB" | write_cfg # no shared token
printf 'KB_TOKEN_ACME=%s\n' "$RIG_TOKEN" >"$HOME/.claude/kb-tokens.env"
chmod 600 "$HOME/.claude/kb-tokens.env"
for r in acme globex; do git init -q "$HOME/work/$r"; done
export KB_SWEEP_INTERVAL=0 # each firing below is this case's own

records() { # <transcript> <cwd> <n> -- n records written in that folder
  "$RIG_PY" - "$1" "$2" "$3" <<'EOF'
import json, sys
with open(sys.argv[1], "a", encoding="utf-8") as fh:
    for i in range(int(sys.argv[3])):
        rec = {"timestamp": "2099-01-01T00:00:00Z", "cwd": sys.argv[2], "i": i, "of": sys.argv[1]}
        fh.write(json.dumps(rec) + "\n") # its own first line, or the hook takes it for a fork
EOF
}
fire_in() { # <transcript> <cwd> <sid>
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$1" "$2" "$3" PreCompact)"
  settle
}

step "started in \$HOME: no repository, no token, nothing sent"
T="$PROJ/s-moves.jsonl"
records "$T" "$HOME" 5
fire_in "$T" "$HOME" s-moves
assert_eq "pinopen	firing" "$(cat "$ST/s-moves.project")" "named after the home folder for now"
assert_file_contains "$LOGF" "flush pinopen NEEDS TOKEN: no KB_TOKEN_PINOPEN in" "and it asks for a token of that name"
assert_file_missing "$ST/s-moves.offset" "nothing was sent"

step "the session enters a repository that has a token: all of it files there"
records "$T" "$HOME/work/acme" 5
fire_in "$T" "$HOME/work/acme" s-moves
wait_log "flush acme ok bytes=.* sid=s-moves" 60 || fail "never sent: $(tail -2 "$LOGF" | tr '\n' '|')"
assert_eq "acme	gitfirst" "$(cat "$ST/s-moves.project")" "the repository's name replaced it"
assert_eq "$(wc -c <"$T" | tr -d ' ')" "$(cat "$ST/s-moves.offset" 2>/dev/null)" "sent from byte 0 to the end"

step "after that the name is final"
records "$T" "$HOME/work/globex" 5
SUMS=$(log_count ' (ok|partial) bytes=')
fire_in "$T" "$HOME/work/globex" s-moves
wait_firing "$SUMS" 60 || fail "the third firing never finished"
assert_eq "acme	gitfirst" "$(cat "$ST/s-moves.project")" "another repository does not take the session over"
assert_eq "acme" "$(stub_field '.session_uri=="session:s-moves"' '.project' | sort -u)" "the KB saw one project"

step "killed after it had moved: the sweep files it, and says so under the new name"
K="$PROJ/s-killed.jsonl"
records "$K" "$HOME" 5
fire_in "$K" "$HOME" s-killed
assert_eq "pinopen	firing" "$(cat "$ST/s-killed.project")" "precondition: the first firing named the home folder"
records "$K" "$HOME/work/acme" 5
touch -d '1 hour ago' "$K"
KB_SWEEP_INTERVAL=1800 bash "$HOOKS/kb-flush-backfill.sh" --auto
assert_eq "acme	gitfirst" "$(cat "$ST/s-killed.project")" "the sweep's firing found the repository"
assert_file_contains "$LOGF" "backfill s-killed acme pushed base=0" "the sweep's own line names acme"

step "the machine's shared token is refused: sent from \$HOME, taken by nobody, still open"
printf '# REMOTE\nKB_REST_URL=%s\nKB_TOKEN=kbg_refused\n' "$STUB" | write_cfg
R="$PROJ/s-refused.jsonl"
records "$R" "$HOME" 5
fire_in "$R" "$HOME" s-refused
wait_log "flush pinopen NEEDS TOKEN: the KB refused the shared KB_TOKEN .* sid=s-refuse" 60 || fail "no refusal: $(tail -2 "$LOGF" | tr '\n' '|')"
assert_eq "0" "$(cat "$ST/s-refused.offset" 2>/dev/null)" "it left a checkpoint of 0"
if [ -e "$ST/s-refused.unsent" ]; then pass "and the mark that nothing was taken"; else fail "no s-refused.unsent"; fi
records "$R" "$HOME/work/acme" 5
fire_in "$R" "$HOME/work/acme" s-refused
wait_log "flush acme ok bytes=.* sid=s-refuse" 60 || fail "never sent: $(tail -2 "$LOGF" | tr '\n' '|')"
assert_eq "acme	gitfirst" "$(cat "$ST/s-refused.project")" "the repository's name replaced it"
assert_eq "$(wc -c <"$R" | tr -d ' ')" "$(cat "$ST/s-refused.offset")" "sent from byte 0 to the end"
assert_file_missing "$ST/s-refused.unsent" "and the mark is gone: the name is final"

step "a work folder without git keeps its name, also with a repository inside it"
printf '# REMOTE\nKB_REST_URL=%s\n' "$STUB" | write_cfg # no shared token
W="$PROJ/s-plain.jsonl"
mkdir -p "$HOME/work/initech"
git init -q "$HOME/work/initech/api"
records "$W" "$HOME/work/initech" 5
fire_in "$W" "$HOME/work/initech" s-plain
assert_file_contains "$LOGF" "flush initech NEEDS TOKEN: no KB_TOKEN_INITECH in" "it asks for a token of that name"
printf 'KB_TOKEN_INITECH=%s\n' "$RIG_TOKEN" >>"$HOME/.claude/kb-tokens.env"
records "$W" "$HOME/work/initech/api" 5
fire_in "$W" "$HOME/work/initech/api" s-plain
wait_log "flush initech ok bytes=.* sid=s-plain" 60 || fail "never sent: $(tail -2 "$LOGF" | tr '\n' '|')"
assert_eq "initech	firing" "$(cat "$ST/s-plain.project")" "the repository inside does not take it over"

finish
