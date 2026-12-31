#!/usr/bin/env bash
# IMAGE: winsim
# CASE: a program's own conversation in a folder that is no project is left out, and the count of
#       conversations that could not be saved comes down again.
# PINS (kb-flush-backfill.sh bf_by_program / bf_left_out / bf_count_stalled, the hook's answer to
#       KB_FLUSH_PROGRAM=1; owner 2026-12-31: every push from one machine said `sweep:STALLED 28`):
#   * a session sends for judges (`claude -p`), each in a folder of its own. The hooks took each
#     folder's name for a project, found no token, tried again every 6 hours, told every new session
#     to make tokens for `r01-f1` and `critic`, and counted all 28 for good. Now the sweep tells the
#     hook when a program sent every prompt, and the hook, which alone knows tokens and folders,
#     leaves it out: one `flush skip:` line. It is asked again only after a change, or a week;
#   * with a word of a person in it, in a repository, or if a prompt does not say where it came from,
#     it goes the old way. Doubt is loud, never silent;
#   * a stalled record counts only while something of its session is left to send. It used to count
#     until the state files were retired (30 to 90 days), whatever had become of the session.
# On a Windows box (paths like D:\fresh\R01-F1); case 88 has the same with other shells.
. /rig/lib.sh
. /rig/program_story.sh

windows() {
  fake_uname_windows
  fake_cygpath
}
BOX=windows program_story "windows" /d/fresh 'D:\fresh\'

finish
