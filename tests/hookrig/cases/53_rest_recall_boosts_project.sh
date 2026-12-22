#!/usr/bin/env bash
# CASE: REST recall floats the session's own project, as the MCP branch does.
# PINS: kb-session-brief.sh's REST branch sends &boost_project=<project slug> on
#       the per-prompt recall AND on the SessionStart brief. The MCP branch always
#       passed boost_project; the REST branch sent only q and k, and every grantee
#       box recalls over REST, so a session there was briefed from the whole KB
#       with no float for its own project (KB 41208, client groups phase 1: the
#       precondition before any sibling read grant is minted). The slug is the one
#       the hooks file sessions under (lower case), URL-encoded.
#       Source: kb-session-brief.sh, the REST branch's search URL ($BOOST).
# EXPECTED RED on the pre-fix hooks: A and B (no boost_project on the wire).
. /rig/lib.sh

new_home boost
cfg_rest
install_hooks >/dev/null
BRIEF="$HOOKS/kb-session-brief.sh"
WORK="$HOME/work/BoostRepo"
mkdir -p "$WORK"
# Substantive (>= 12 chars, >= 2 content words) and rig-specific.
Q="rig boost fixture: recall floats boostrepo knowledge first"
boosts() { stub_field '.path=="/api/search"' '.boost_project' | tr '\n' ' ' | sed 's/ $//'; }

step "A. a substantive prompt: the REST search carries this project's boost"
stub_reset
fire "$BRIEF" "$(prompt_event "$Q" "$WORK")"
assert_eq "0" "$RC" "prompt: exits 0"
assert_contains "$OUT" "[KB recall" "prompt: prints the recall block"
assert_eq "1" "$(stub_count '.path=="/api/search"')" "prompt: one REST search"
assert_eq "boostrepo" "$(boosts)" "prompt: boost_project is the lower-case project slug"

step "B. a session start: the brief's REST search carries the same boost"
stub_reset
fire "$BRIEF" "$(start_event startup "$WORK")"
assert_eq "0" "$RC" "start: exits 0"
assert_eq "1" "$(stub_count '.path=="/api/search"')" "start: one REST search"
assert_eq "boostrepo" "$(boosts)" "start: boost_project is the lower-case project slug"

finish
