#!/usr/bin/env bash
# IMAGE: bash32
# CASE: a fork of a conversation sends what was said in it, not the copy that it begins with.
# PINS (the KB FORK v1 block: kb_fork_start / kb_fork_sent / kb_fork_mark, kb_decide_offset, the
#       sweep's `branch` rows):
#   * every copied record is written anew with `forkedFrom`, so no byte is shared and the
#     comparison with a sibling (case 35) finds nothing: a fork sent its whole history again;
#   * a fork of a conversation that is older than the trust stamp was refused as unseeded, with
#     all that was said in it since. Now the sweep sends that, and nothing else;
#   * a copy is only left out if the original's checkpoint reaches the last copied message, or if
#     the transcript may not be sent from the start anyway; else the KB decides about it;
#   * the mark counts only as a field of the record itself.
# On the rig's bash and on the bash 3.2 of macOS.
. /rig/lib.sh
. /rig/fork_story.sh

fork_story "new bash"
RIG_BASEPATH="/opt/bash32:/usr/local/bin:/usr/bin:/bin"
fork_story "bash 3.2"
case "$(bash -c 'echo "$BASH_VERSION"')" in 3.2*) pass "that was bash 3.2" ;; *) fail "bash 3.2 is not first on PATH" ;; esac

finish
