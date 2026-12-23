#!/usr/bin/env bash
# CASE: after a compaction the KB is told that the session has lost its notes.
# PINS: the KB shows a session no note twice (src/kbcore/recall.py). A compaction takes the
#       notes out of the context, so on SessionStart with source=compact kb-session-brief.sh
#       sends the event `reset` for this session. It prints nothing for it and searches nothing.
#       It sends none on a resume or a fork (the context is still there), over another
#       transport, with recall switched off, with a hot breaker, or to a KB that did not answer
#       a moment ago; and a dead KB does not hold the session up.
. /rig/lib.sh

new_home recallreset
cfg_rest
install_hooks >/dev/null
BRIEF="$HOOKS/kb-session-brief.sh"
WORK="$HOME/work/resetrepo"
mkdir -p "$WORK"
start() { # <source>
  stub_reset
  fire "$BRIEF" "$(start_event "$1" "$WORK" | "$RIG_JQ" -c '.session_id = "sess-63"')"
  assert_eq "0" "$RC" "$1: exits 0"
}
resets() { stub_count '.path=="/api/recall" and .event=="reset"'; }

step "a compaction"
start compact
assert_empty_file "$OUT_FILE" "prints nothing"
assert_eq "reset|resetrepo|sess-63|" "$(stub_field '.path=="/api/recall"' '"\(.event)|\(.project)|\(.session)|\(.text)"')" "one reset for this session, without a text"
assert_eq "1" "$(stub_total)" "and nothing else"

step "a resume and a fork keep their context"
for src in resume fork; do
  start "$src"
  assert_eq "0" "$(stub_total)" "$src: no request"
done

step "switched off, over MCP, with a hot breaker, or after a KB that did not answer"
printf 'KB_PROMPT_RECALL=0\n' >>"$CFG"
start compact
assert_eq "0" "$(resets)" "recall is off: none"
cfg_mcp
start compact
assert_eq "0" "$(resets)" "MCP: none"
cfg_rest
date +%s >"$HOOKS/state/.recall-breaker.stamp"
start compact
assert_eq "0" "$(resets)" "hot breaker: none"
rm -f "$HOOKS/state/.recall-breaker.stamp"
date +%s >"$HOOKS/state/.mail-note-down.stamp"
start compact
assert_eq "0" "$(resets)" "it did not answer a moment ago: none"
rm -f "$HOOKS/state/.mail-note-down.stamp"
start compact
assert_eq "1" "$(resets)" "control: and now it is sent"

step "a slow KB does not hold the session up"
stub_reset
stub_recall '{"ms": 30000}'
T0=$(date +%s)
fire "$BRIEF" "$(start_event compact "$WORK")"
assert_eq "0" "$RC" "exits 0"
assert_le "$(($(date +%s) - T0))" 9 "within its few seconds"
assert_empty_file "$OUT_FILE" "without a word"

step "a compaction that is briefed again (KB_BRIEF_ON_RESUME=1) starts afresh"
export KB_BRIEF_ON_RESUME=1
start compact
unset KB_BRIEF_ON_RESUME
assert_eq "1" "$(stub_count '.path=="/api/recall" and .event=="start"')" "it asks for the notes of a start"
assert_contains "$OUT" "[KB pre-brief" "and prints them"

finish
