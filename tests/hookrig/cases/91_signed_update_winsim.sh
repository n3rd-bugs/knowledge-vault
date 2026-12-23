#!/usr/bin/env bash
# IMAGE: winsim
# CASE: the same on (simulated) Git Bash
# PINS: case 90 without setsid and flock, with a `timeout` that is the wait command of
#       Windows, and with settings written there, so each value ends in a CR.
. /rig/lib.sh

new_home "First Last"
fake_uname_windows
fake_cygpath
fake_win32_timeout
record_nohup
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

finish
