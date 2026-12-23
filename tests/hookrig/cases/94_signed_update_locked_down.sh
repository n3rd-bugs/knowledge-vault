#!/usr/bin/env bash
# IMAGE: nojson
# TMP: noexec
# CASE: the same on a locked-down machine: no JSON tool but the jq beside the hooks, and a /tmp
#       where no program may start
# PINS: the self-test of a release has to work wherever the hooks do. It did not see that jq in
#       an update by hand, and could not start its stand-ins in such a /tmp: the machine kept its
#       old scripts for good, and its real systemctl was called.
. /rig/lib.sh

new_home "locked down"
mkdir -p "$HOOKS" "$HOME/bin"
cp "$RIG_JQ" "$HOOKS/jq"
chmod +x "$HOOKS/jq"
printf '#!/bin/sh\nexit 0\n' >/tmp/starts
chmod +x /tmp/starts
if command -v jq python3 >/dev/null 2>&1 || /tmp/starts 2>/dev/null; then
  fail "this machine is not locked down -- the case would prove nothing"
fi
printf '#!/bin/sh\necho "$*" >>"$HOME/systemctl.calls"\nexit 1\n' >"$HOME/bin/systemctl"
chmod +x "$HOME/bin/systemctl"
export PATH="$HOME/bin:$PATH"

. /rig/signed_update.sh
signed_update_story

step "only the installer asks the systemctl of this machine, and nothing is switched on"
assert_eq "" "$(grep -v '^--user is-' "$HOME/systemctl.calls")" "the self-test has its own"

finish
