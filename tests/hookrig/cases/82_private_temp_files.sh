#!/usr/bin/env bash
# CASE: nobody else on the machine can read the session's text while it is sent.
# PINS (flush-session-to-kb.sh, the umask in the sending children): the chunk, the request body
#       and the helper's request file in /tmp are raw transcript text. Scrubbing happens on the
#       server, so they hold every secret the session saw. They were 0644 for as long as the
#       upload took: seconds, or two minutes when the KB did not answer.
#   * over REST and over MCP, with a KB that takes 3 s to answer: files are there, and none of
#     them can be read by the group or by others;
#   * nothing is left behind afterwards.
. /rig/lib.sh

umask 022
any_files() { find /tmp -type f -user "$(id -un)" 2>/dev/null; }
open_files() { find /tmp -type f -user "$(id -un)" \( -perm -040 -o -perm -004 \) 2>/dev/null; }

for mode in rest mcp; do
  step "$mode: the files of a slow upload"
  new_home "private-$mode"
  stub_reset
  "cfg_$mode"
  install_hooks >/dev/null
  export KB_SWEEP_INTERVAL=0
  mkdir -p "$HOME/work/slow"
  T="$HOME/work/slow/t.jsonl"
  mk_transcript "$T" 30 secret
  printf '{"half":' >>"$T" # cut off at the last whole line: the chunk file is then a new one
  assert_eq "" "$(any_files)" "precondition: /tmp holds no file of ours"
  stub_delay 3000
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$T" "$HOME/work/slow" "s-$mode" PreCompact)"
  MOST=0
  OPEN=""
  i=0
  while [ "$i" -lt 100 ] && ! grep -q " partial bytes=" "$LOGF" 2>/dev/null; do
    n=$(any_files | wc -l | tr -d ' ')
    [ "$n" -gt "$MOST" ] && MOST=$n
    OPEN="$OPEN$(open_files)"
    i=$((i + 1))
    sleep 0.1
  done
  assert_ge "$MOST" "2" "the upload keeps files in /tmp while it runs (at most $MOST at once)"
  assert_eq "" "$OPEN" "none of them can be read by anybody else"
  wait_log "flush slow partial bytes=.* sid=s-$mode" 30 || fail "the upload never finished: $(tail -2 "$LOGF" | tr '\n' '|')"
  settle
  assert_eq "" "$(any_files)" "and none is left"
  stub_delay 0
done

finish
