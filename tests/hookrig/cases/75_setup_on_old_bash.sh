#!/usr/bin/env bash
# IMAGE: bash32
# CASE: setting up and updating a machine with the bash that macOS ships
# PINS: case 52 runs the hooks on bash 3.2; this one runs the parts of install.sh and
#       update.sh that it does not reach: a shared settings entry behind a link and with a
#       byte-order mark, a second project's code, a code that is not used, and an update with
#       dead tokens. Nothing on stderr that a newer bash does not print.
. /rig/lib.sh

new_home "old bash"
export PATH="$HOME/bin:/opt/bash32:$RIG_BASEPATH"
assert_contains "$(bash -c 'echo "$BASH_VERSION"')" "3.2." "the scripts under test get bash 3.2"
LIVE="kbg_live00000000000000000000000000000000000"
cfg_rest kbg_dead_shared
printf 'KB_TOKEN_FIRST=%s\nKB_TOKEN_GONE=kbg_dead_gone\n' "$LIVE" >"$HOME/.claude/kb-tokens.env"
chmod 600 "$HOME/.claude/kb-tokens.env"
mkdir -p "$HOME/dot files"
printf '\xef\xbb\xbf{"hooks":{"Stop":[{"matcher":"","hooks":[{"type":"command","command":"%s Stop"},{"type":"command","command":"say done"}]}]}}' \
  "$HOOKS/kb-hook-dispatch.sh" >"$HOME/dot files/settings.json"
ln -s "$HOME/dot files/settings.json" "$SETTINGS"

step "a second project's code"
stub_reset
stub_enrol_project second-repo
CODE="kbe_$(printf 'h%.0s' $(seq 1 28))"
OUT=$(KB_ENROL_CODE="$CODE" KB_REST_URL="$STUB" KB_MACHINE=old-mac install_hooks 2>"$HOME/err.txt")
assert_eq "0|" "$?|$(cat "$HOME/err.txt")" "exits 0 with nothing on stderr"
assert_eq "kb-tokens.env: 3 tokens" "kb-tokens.env: $(grep -c '^KB_TOKEN_' "$HOME/.claude/kb-tokens.env") tokens" "one line more"
assert_eq "old-mac" "$(stub_field '.path=="/api/enrol"' '.machine')" "under the machine's own name"
assert_eq "say done|$HOOKS/kb-hook-dispatch.sh Stop" "$(jq -r '[.hooks.Stop[].hooks[].command] | join("|")' "$SETTINGS")" "the user's hook is still there"
if [ -L "$SETTINGS" ]; then pass "and the link"; else fail "the link became a file"; fi

step "the same code again"
OUT=$(KB_ENROL_CODE="$CODE" KB_REST_URL="$STUB" install_hooks 2>"$HOME/err.txt")
assert_eq "3" "$?" "exit 3"
assert_contains "$(cat "$HOME/err.txt")" "NOT used: the KB refused this code" "with the reason"

step "an update with dead tokens"
printf 'KB_TOKEN_FIRST=%s\nKB_TOKEN_GONE=kbg_dead_gone\n' "$LIVE" >"$HOME/.claude/kb-tokens.env"
OUT=$(bash "$HOOKS/update.sh" 2>"$HOME/err.txt")
assert_eq "0|" "$?|$(cat "$HOME/err.txt")" "exits 0 with nothing on stderr"
assert_contains "$OUT" "accepted KB_TOKEN_FIRST (it refused KB_TOKEN, KB_TOKEN_GONE)" "with the one that works"

step "a settings file that is no JSON"
printf '{"a": 1,}\n' >"$HOME/dot files/settings.json"
OUT=$(install_hooks 2>&1)
assert_eq "1" "$?" "exit 1"
assert_contains "$OUT" "cannot be used" "with the reason"

finish
