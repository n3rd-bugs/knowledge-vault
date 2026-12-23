#!/usr/bin/env bash
# IMAGE: bash32
# CASE: the same with the bash that macOS ships
# PINS: case 90 on bash 3.2, which knows less than the bash that these scripts are written on.
#       The self-test of a release runs on it too, so a script that only a newer bash can read
#       never gets installed there.
. /rig/lib.sh

new_home "old bash"
export PATH="$HOME/bin:/opt/bash32:$RIG_BASEPATH"
assert_contains "$(bash -c 'echo "$BASH_VERSION"')" "3.2." "the scripts under test get bash 3.2"
. /rig/signed_update.sh
signed_update_story

step "a script that only a newer bash can read"
echo KB_HOOK_AUTO_UPDATE=1 >>"$CFG"
stub_release '{"age_days": 7.05, "add": {"kb-mail.sh": "cat <(case 1 in 1) echo one ;; esac)"}}'
look_now
bash "$HOOKS/update.sh" --auto
assert_eq "failed" "$(state result)" "stays out"
assert_contains "$(state why)" "syntax error" "with the reason"

finish
