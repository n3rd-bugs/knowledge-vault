#!/usr/bin/env bash
# CASE: only a whole answer of the KB comes into a session.
# PINS: POST /api/recall ends every answer with the line `@kb-recall`. An answer without it is
#       a login page, a gateway, or the KB's own text cut off, so kb-session-brief.sh prints
#       none of it, says so once in its log, and trips the breaker like any other failure. An
#       error of the KB is logged with the address that was asked; a refused token is logged and
#       trips nothing, because the KB answers that at once.
. /rig/lib.sh

new_home recallforeign
cfg_rest
install_hooks >/dev/null
BRIEF="$HOOKS/kb-session-brief.sh"
WORK="$HOME/work/foreignrepo"
mkdir -p "$WORK"
BRK="$HOOKS/state/.recall-breaker.stamp"
n=0
ask() { # <what the KB does> <label> -> a new prompt with a cold breaker
  stub_reset
  rm -f "$BRK"
  : >"$LOGF"
  stub_recall "$1"
  n=$((n + 1))
  fire "$BRIEF" "$(prompt_event "how does the relay gauge number $n work" "$WORK")"
  assert_eq "0" "$RC" "$2: exits 0"
  assert_empty_file "$OUT_FILE" "$2: prints nothing"
  assert_eq "0" "$(stub_count '.path=="/api/search"')" "$2: no search instead"
}
tripped() { if [ -f "$BRK" ]; then pass "$1: the breaker tripped"; else fail "$1: no breaker stamp"; fi; }

step "something else answers, or the KB's answer is cut off"
ask '{"body": "<html><body>Sign in to continue</body></html>\n"}' "a page"
assert_eq "1" "$(log_count 'RECALL UNAVAILABLE: .*endpoint=http://[^ ]*/api/recall unparseable rc=1 status=200')" "a page: one line in the log"
assert_eq "0" "$(log_count 'Sign in')" "a page: and nothing of the page"
tripped "a page"
ask '{"body": "[KB recall · project x] a heading\n- [note · verified"}' "cut off"
tripped "cut off"
ask '{"body": "- [note · verified\n@kb-recall and more\n"}' "a last line that is longer"
ask '{"body": "- [note · verified @kb-recall\n"}' "a last line that is not one of its own"

step "the KB fails"
ask '{"status": 500}' "a 500"
assert_eq "1" "$(log_count 'RECALL UNAVAILABLE: .*endpoint=http://[^ ]*/api/recall rc=0 status=500')" "a 500: logged with the address"
tripped "a 500"

step "the KB refuses the token"
cfg_rest "kbg_wrong000000000000000000000000000000000000"
ask '{}' "a refused token"
assert_eq "1" "$(log_count 'RECALL UNAVAILABLE: .*/api/recall credential refused rc=0 status=401')" "logged"
assert_file_missing "$BRK" "no breaker: the next prompt asks again"

finish
