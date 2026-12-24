#!/usr/bin/env bash
# IMAGE: nojq
# CASE: the same as case 84 where python3 is the only JSON tool.
. /rig/lib.sh
. /rig/fork_story.sh

fork_story "no jq"

finish
