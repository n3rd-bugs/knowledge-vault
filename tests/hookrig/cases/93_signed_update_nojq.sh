#!/usr/bin/env bash
# IMAGE: nojq
# CASE: the same without jq, and on a machine that cannot check a signature
# PINS: case 90 where python3 is the only JSON tool. Then without a working ssh-keygen: the
#       installed scripts stay, the session says why, and that updates are made by hand again.
. /rig/lib.sh

new_home "no jq"
. /rig/signed_update.sh
signed_update_story

step "ssh-keygen is gone"
echo KB_HOOK_AUTO_UPDATE=1 >>"$CFG"
printf '#!/bin/sh\necho "unknown option -- Y" >&2\nexit 1\n' >"$HOME/bin/ssh-keygen"
chmod +x "$HOME/bin/ssh-keygen"
BEFORE=$(all_hooks)
stub_release '{"age_days": 7.05, "add": {"kb-mail.sh": "# unchecked"}}'
look_now
bash "$HOOKS/update.sh" --auto
assert_eq "no-signer" "$(state result)" "the state says so"
assert_eq "$BEFORE" "$(all_hooks)" "no script changed"
start_session
assert_contains "$OUT" "can no longer check signatures" "the session tells"
assert_contains "$OUT" "OUT OF DATE" "and what to do"

step "a new machine without it"
new_home "poor machine"
mkdir -p "$HOME/bin"
printf '#!/bin/sh\nexit 1\n' >"$HOME/bin/ssh-keygen"
chmod +x "$HOME/bin/ssh-keygen"
cfg_rest
echo KB_SWEEP_INTERVAL=0 >>"$CFG"
OUT=$(KB_REST_URL="$STUB" KB_TOKEN="$RIG_TOKEN" install_hooks 2>&1)
assert_eq "0" "$?" "install.sh exits 0"
assert_contains "$OUT" "updates:  by hand" "updated by hand"
assert_contains "$OUT" "OpenSSH 8.1" "and it says what is missing"
OUT=$(bash "$HOOKS/update.sh" 2>&1)
assert_eq "0" "$?" "which works as before"

finish
