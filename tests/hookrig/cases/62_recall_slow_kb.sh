#!/usr/bin/env bash
# CASE: a KB that takes the question and does not answer costs one prompt, not every prompt.
# PINS: kb-session-brief.sh gives the KB 26 s, so it is still alive to log the failure and to
#       trip the breaker: its dispatcher ends it after 34 s (kb-hook-dispatch.sh), and a hook
#       that was killed first left no trace, so every prompt waited again.
. /rig/lib.sh

new_home recallslow
cfg_rest
install_hooks >/dev/null
WORK="$HOME/work/slowrepo"
mkdir -p "$WORK"
stub_reset
stub_recall '{"ms": 60000}'
T0=$(date +%s)
printf '%s' "$(prompt_event "how does the relay gauge work here" "$WORK")" |
  "$HOOKS/kb-hook-dispatch.sh" UserPromptSubmit >"$HOME/out.txt" 2>"$HOME/err.txt"
assert_eq "0" "$?" "the prompt goes on"
TOOK=$(($(date +%s) - T0))
assert_ge "$TOOK" 20 "it did wait for the KB"
assert_le "$TOOK" 33 "but not until it was killed"
assert_empty_file "$HOME/out.txt" "nothing is printed"
assert_eq "1" "$(log_count 'RECALL UNAVAILABLE: event=UserPromptSubmit .*/api/recall rc=28')" "one line in the log"
T0=$(date +%s)
printf '%s' "$(prompt_event "how is the second relay gauge calibrated" "$WORK")" |
  "$HOOKS/kb-hook-dispatch.sh" UserPromptSubmit >"$HOME/out.txt" 2>"$HOME/err.txt"
assert_le "$(($(date +%s) - T0))" 5 "the next prompt does not wait"
assert_contains "$(cat "$HOME/out.txt")" "[KB recall] skipped: breaker hot" "and says why it has no notes"

finish
