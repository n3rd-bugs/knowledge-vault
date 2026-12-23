#!/usr/bin/env bash
# CASE: update.sh on a machine with dead tokens
# PINS: it used one credential, the shared token or the first KB_TOKEN_* line. A re-issued
#       token leaves its dead line first, a project ends, and the shared token does not work
#       away from the KB server: each of these kept a machine on old hooks for good, while the
#       pre-brief named this very command. Now the shared token is tried, then the project
#       tokens from the newest line up, of each name the last line; four tries at most, because
#       the KB counts refusals towards an alarm, and the last one is the oldest name (the main
#       project, often). The variable that worked is named, its value never.
. /rig/lib.sh

new_home "dead tokens"
LIVE="kbg_live00000000000000000000000000000000000"
cfg_rest kbg_dead_shared
TOKENS="$HOME/.claude/kb-tokens.env"
cat >"$TOKENS" <<EOF
KB_TOKEN_ACME=kbg_dead_acme_before_it_was_reissued
KB_TOKEN_OLD_REPO=kbg_dead_old
export KB_TOKEN_ACME="$LIVE"  # the hooks run this file: the last line counts
KB_TOKEN_GLOBEX=kbg_dead_globex
EOF
chmod 600 "$TOKENS"
install_hooks >/dev/null 2>&1
SERVER_V=$("$RIG_CURL" -fsS -H "Authorization: Bearer $RIG_TOKEN" "$STUB/api/setup/manifest.json" | jq -r .version)

step "it updates with the token that still works"
stub_reset
# A code that the setup block left in this shell must not turn an update into a failure.
OUT=$(KB_ENROL_CODE=kbe_spent bash "$HOOKS/update.sh" 2>&1)
assert_eq "0" "$?" "update.sh exits 0"
assert_contains "$OUT" "the KB accepted KB_TOKEN_ACME (it refused KB_TOKEN, KB_TOKEN_GLOBEX)" "the variables are named"
assert_not_contains "$OUT" "kbg_" "and no value"
assert_eq "2" "$(stub_count '.status==401')" "two refusals, not one for every line"
assert_eq "$SERVER_V" "$(cat "$HOOKS/.setup-version" 2>/dev/null)" "the new hooks are verified and stamped"

step "only dead tokens: four tries, and the way out"
for n in 1 2 3 4 5 6; do echo "KB_TOKEN_P$n=kbg_dead_$n"; done >"$TOKENS"
echo untouched >"$HOOKS/.setup-version"
stub_reset
OUT=$(bash "$HOOKS/update.sh" 2>&1)
assert_eq "1" "$?" "update.sh exits 1"
assert_eq "4" "$(stub_count '.status==401')" "the shared token and three more"
assert_contains "$OUT" "KB_TOKEN, KB_TOKEN_P6, KB_TOKEN_P5, KB_TOKEN_P1" "the newest lines and the oldest, by name"
assert_contains "$OUT" "kb_setup(project=" "it says how to get a new one"
assert_eq "untouched" "$(cat "$HOOKS/.setup-version")" "nothing was changed"

step "a KB that is not reached is asked once"
cfg_rest kbg_dead_shared http://127.0.0.1:9
OUT=$(bash "$HOOKS/update.sh" 2>&1)
assert_eq "1" "$?" "update.sh exits 1"
assert_contains "$OUT" "000 = not reached" "and says so"
assert_not_contains "$OUT" "refused" "without blaming a token"

finish
