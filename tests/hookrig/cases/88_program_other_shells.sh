#!/usr/bin/env bash
# IMAGE: bash32
# CASE: the same as case 87 on Linux, with the rig's bash and with the bash 3.2 of macOS.
. /rig/lib.sh
. /rig/program_story.sh

program_story "new bash" "$RIG_HOMEBASE/new-bash/fresh" "$RIG_HOMEBASE/new-bash/fresh/"
RIG_BASEPATH="/opt/bash32:/usr/local/bin:/usr/bin:/bin"
program_story "bash 3.2" "$RIG_HOMEBASE/bash-3-2/fresh" "$RIG_HOMEBASE/bash-3-2/fresh/"
case "$(bash -c 'echo "$BASH_VERSION"')" in 3.2*) pass "that was bash 3.2" ;; *) fail "bash 3.2 is not first on PATH" ;; esac

finish
