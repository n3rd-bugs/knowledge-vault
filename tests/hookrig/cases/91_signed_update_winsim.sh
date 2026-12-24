#!/usr/bin/env bash
# IMAGE: winsim
# CASE: the same on (simulated) Git Bash
# PINS: case 90 with the OSTYPE of Git Bash, under which each script puts /usr/bin in front of
#       its PATH: what a caller has put there first, such as the stand-in curl of the self-test,
#       comes after the real programs. With programs of Windows that have the name of another
#       one, without setsid and flock, with a `timeout` that is the wait command of Windows, and
#       with settings written there, so each value ends in a CR.
. /rig/lib.sh

new_home "First Last"
fake_uname_windows
fake_cygpath
fake_win32_timeout
export OSTYPE=msys
# C:\Windows\System32 has other programs of these names. This shell uses none of them.
for name in find sort ssh-keygen; do
  printf '#!/bin/sh\necho "%s $*" >>"$HOME/windows.calls"\nexit 2\n' "$name" >"$HOME/bin/$name"
  chmod +x "$HOME/bin/$name"
done
# A function, because a recorder in $HOME/bin comes after /usr/bin now (record_nohup).
nohup() { echo "nohup $*" >>"$HOME/detach.calls" && command nohup "$@"; }
export -f nohup
. /rig/signed_update.sh
signed_update_story
assert_file_contains "$HOME/detach.calls" "update.sh --auto" "the update runs beside the session, with nohup"

step "settings with the line ends of Windows"
printf 'KB_REST_URL=%s\r\nKB_TOKEN=%s\r\nKB_SWEEP_INTERVAL=0\r\nKB_HOOK_AUTO_UPDATE=1\r\nKB_HOOK_UPDATE_DAYS=0\r\n' \
  "$STUB" "$RIG_TOKEN" | write_cfg
stub_release '{"age_days": 0.01, "add": {"kb-mail.sh": "# with a CR"}}'
look_now
bash "$HOOKS/update.sh" --auto
assert_eq "ok $VERSION" "$(state result) $(installed)" "it is installed, without a wait"
assert_file_missing "$HOME/windows.calls" "no program of Windows was taken for the one of Git Bash"

finish
