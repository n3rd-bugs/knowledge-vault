#!/usr/bin/env bash
# CASE: a machine keeps its hooks up to date by itself
# PINS: only what the KB's own key has signed is installed, a week after it was released; the
#       session that starts it does not wait; what is refused or does not run here changes
#       nothing and is said once; an installation that was cut off is taken back. The steps are
#       in signed_update.sh. The home folder has a space in its name.
. /rig/lib.sh

new_home "keeps up"
. /rig/signed_update.sh
signed_update_story

finish
