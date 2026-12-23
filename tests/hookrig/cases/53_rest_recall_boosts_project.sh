#!/usr/bin/env bash
# CASE: recall over REST floats the session's own project, also with a KB from before
#       POST /api/recall.
# PINS: kb-session-brief.sh names the project (its slug, lower case) on the per-prompt recall
#       and on the SessionStart brief. A KB that does not know the route answers 404 (one that
#       takes it differently 400, 405 or 422); then the hook searches by itself, as it did
#       before: GET /api/search with &boost_project, 3 hits for a prompt and 5 for a start, one
#       line for each under its own heading. That fallback sent only q and k once, so a session
#       was briefed from the whole KB with no float for its own project (KB 41208).
. /rig/lib.sh

new_home boost
cfg_rest
install_hooks >/dev/null
BRIEF="$HOOKS/kb-session-brief.sh"
WORK="$HOME/work/BoostRepo"
mkdir -p "$WORK"
# Substantive (>= 12 chars, >= 2 content words) and rig-specific.
Q="rig boost fixture: recall floats boostrepo knowledge first"
search() { stub_field '.path=="/api/search"' '"\(.boost_project) \(.k) \(.query)"'; }

step "A. the KB knows the route: it is told the project"
stub_reset
fire "$BRIEF" "$(prompt_event "$Q" "$WORK")"
fire "$BRIEF" "$(start_event startup "$WORK")"
assert_eq "prompt boostrepo,start boostrepo" "$(stub_field '.path=="/api/recall"' '"\(.event) \(.project)"' | paste -sd,)" "for a prompt and for a start"
assert_eq "0" "$(stub_count '.path=="/api/search"')" "and the hook does not search"

step "B. a KB that does not know the route: the hook searches by itself"
i=0
for status in 404 405 400 422; do
  i=$((i + 1))
  stub_reset
  stub_recall "{\"status\": $status}"
  fire "$BRIEF" "$(prompt_event "$Q, take $i" "$WORK")"
  assert_eq "0" "$RC" "$status: exits 0"
  assert_eq "boostrepo 3 $Q, take $i" "$(search)" "$status: one search, with the project"
done
assert_contains "$OUT" "[KB recall · project boostrepo] Knowledge-base matches for THIS prompt" "under its own heading"
assert_eq "3" "$(printf '%s\n' "$OUT" | grep -c '^- \[')" "one line for each hit"
assert_contains "$OUT" "- [decision · kb-system · verified] REST hit 0 — snippet 0" "as it always looked"
stub_reset
stub_recall '{"status": 404}'
fire "$BRIEF" "$(start_event startup "$WORK")"
assert_eq "boostrepo 5 boostrepo" "$(search)" "a start: 5 hits, asked with the project's name"
assert_contains "$OUT" "[KB pre-brief · project boostrepo]" "a start: under its own heading"
assert_eq "0" "$(log_count 'RECALL UNAVAILABLE')" "an older KB is no failure"

finish
