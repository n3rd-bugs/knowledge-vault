#!/usr/bin/env bash
# CASE: every session is told about its session mail when it starts.
# PINS: a session cannot use what it has never heard of (owner decision 2026-12-18), so
#       kb-session-brief.sh prints what the KB says about the session's mail
#       (kb-mail.sh note -> GET /api/mail/note):
#         * on startup and clear once, before the pre-brief;
#         * on resume, compact and fork it is ALL that is printed: no manifest, no
#           search, no pre-brief (a compaction also tells the KB that the session has
#           lost its notes, case 63);
#         * asked with the project's OWN token, never with the shared one (mail refuses
#           that), and at the name this session has used before;
#         * never in an unattended run (claude -p), which would take the mail of the
#           session that is meant, and never with KB_MAIL_NOTE=0 or a hot breaker;
#         * an answer that is not the KB's is not printed, an empty one adds nothing, and
#           a dead KB costs a resumed session a bounded wait and no words, and is not asked
#           again for five minutes;
#         * the token goes where kb-flush.env says, whatever address the environment names;
#         * a prompt never asks.
#       Source: kb-session-brief.sh, the SessionStart branch; kb-mail.sh, `note`.
. /rig/lib.sh

new_home mailnote
WORK="$HOME/work/noterepo"
mkdir -p "$WORK"
local_stub
cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"
OWN="kbg_note00000000000000000000000000000000000"
tokens() { printf 'KB_TOKEN_NOTEREPO=%s\n' "$OWN" >"$HOME/.claude/kb-tokens.env"; chmod 600 "$HOME/.claude/kb-tokens.env"; }
tokens
install_hooks >/dev/null
BRIEF="$HOOKS/kb-session-brief.sh"
NOTE="[KB mail] You can write to other sessions as noterepo/rig"
asked() { stub_count '.path=="/api/mail/note"'; }
start() { # <source> [session id]
  stub_reset
  fire "$BRIEF" "$(printf '%s' "$(start_event "$1" "$WORK")" | "$RIG_JQ" -c --arg s "${2:-sess-note}" '.session_id = $s')"
  assert_eq "0" "$RC" "$1: exits 0"
}

step "A. the installer put the script beside the hooks"
if [ -x "$HOOKS/kb-mail.sh" ]; then pass "kb-mail.sh is installed +x"; else fail "kb-mail.sh is missing"; fi
assert_eq "0" "$(jq '[.. | strings | select(contains("kb-mail.sh"))] | length' "$SETTINGS")" "and it is registered for no event"

step "B. a new session gets the note and the pre-brief"
for src in startup clear; do
  start "$src"
  assert_eq "1" "$(printf '%s\n' "$OUT" | grep -cF "$NOTE.")" "$src: the note is there once"
  assert_eq "1" "$(asked)" "$src: asked once"
  assert_eq "$OWN" "$(stub_field '.path=="/api/mail/note"' '.bearer')" "$src: with the project's own token"
  assert_not_contains "$OUT" "@kb-mail" "$src: the technical last line is not shown"
done
# The stub accepts only the shared token for a search, so the pre-brief needs that one.
printf 'KB_TOKEN_NOTEREPO=%s\n' "$RIG_TOKEN" >"$HOME/.claude/kb-tokens.env"
start startup
assert_contains "$OUT" "[KB pre-brief" "startup: the pre-brief is still there"
case "$OUT" in *"[KB mail]"*"[KB pre-brief"*) pass "the note comes first" ;; *) fail "the note does not come before the pre-brief" ;; esac

step "C. a resumed, compacted or forked session gets the note and nothing else"
for src in resume compact fork; do
  start "$src"
  assert_eq "$NOTE." "$OUT" "$src: only the note"
  want="/api/mail/note"
  [ "$src" != compact ] || want="/api/mail/note /api/recall"
  assert_eq "$want" "$(stub_field true '.path' | sort | paste -sd' ' -)" "$src: no manifest and no search"
done
tokens

step "D. a session that has used a name is told at that name"
printf 'sess-note noterepo orchestrator\nother noterepo build\n' >"$HOME/.claude/.kb-mail-names"
start compact
assert_eq "$NOTE/orchestrator." "$OUT" "the name of this session"
start compact sess-new
assert_eq "$NOTE." "$OUT" "another session has none"
rm -f "$HOME/.claude/.kb-mail-names"

step "E. an unattended run is not told"
CLAUDE_CODE_SESSION_ATTENDED=0 start startup
assert_eq "0" "$(asked)" "claude -p: not asked"
CLAUDE_CODE_ENTRYPOINT=sdk-cli start resume
assert_empty_file "$OUT_FILE" "claude -p of a version that only names its entry point: nothing"
assert_eq "0" "$(stub_total)" "and no request"
CLAUDE_CODE_ENTRYPOINT=sdk-cli CLAUDE_CODE_SESSION_ATTENDED=1 start resume
assert_eq "$NOTE." "$OUT" "control: somebody is there"

step "F. the off switch, the shared token and a hot breaker"
printf 'KB_MAIL_NOTE=0\n' >>"$CFG"
start resume
assert_empty_file "$OUT_FILE" "KB_MAIL_NOTE=0: nothing"
assert_eq "0" "$(stub_total)" "KB_MAIL_NOTE=0: no request"
cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"
rm -f "$HOME/.claude/kb-tokens.env"
start resume
assert_empty_file "$OUT_FILE" "only the shared token: nothing"
assert_eq "0" "$(stub_total)" "only the shared token: no request"
tokens
BRK="$HOOKS/state/.recall-breaker.stamp"
assert_file_contains "$BRIEF" ".recall-breaker.stamp" "the breaker's file is still called that"
mkdir -p "$HOOKS/state"
date +%s >"$BRK"
start resume
assert_eq "0" "$(stub_total)" "a hot breaker: no request"
rm -f "$BRK"
start resume
assert_eq "$NOTE." "$OUT" "control: cold again"

step "G. only an answer of the KB is printed"
answer() { "$RIG_CURL" -sS -X POST "$STUB/__note" --data-binary "$1" >/dev/null; }
DOWN="$HOOKS/state/.mail-note-down.stamp"
quiet() { # <answer> <label>
  stub_reset
  rm -f "$DOWN"
  answer "$1"
  fire "$BRIEF" "$(start_event resume "$WORK")"
  assert_eq "0" "$RC" "$2: exits 0"
  assert_empty_file "$OUT_FILE" "$2: prints nothing"
  assert_eq "1" "$(asked)" "$2: it did ask"
}
quiet '<html>Please log in to this network</html>' "a login page"
quiet '[KB mail] cut off in the mid' "a cut answer"
quiet $'\n@kb-mail\n' "nothing to say"

step "H. a KB that does not answer costs a bounded wait and no words"
rm -f "$DOWN"
cfg_rest "$RIG_TOKEN" "http://127.0.0.1:9"
fire "$BRIEF" "$(start_event resume "$WORK")"
assert_eq "0" "$RC" "refused: exits 0"
assert_empty_file "$OUT_FILE" "refused: prints nothing"
if [ -s "$DOWN" ]; then pass "refused: noted"; else fail "refused: nobody noted the failure"; fi
# One that takes the connection and then says nothing is the slowest kind.
"$RIG_PY" -c 'import socket, time
s = socket.socket(); s.bind(("127.0.0.1", 8001)); s.listen(50); time.sleep(120)' &
for _ in $(seq 1 50); do (exec 4<>/dev/tcp/127.0.0.1/8001) 2>/dev/null && break; sleep 0.1; done
cfg_rest "$RIG_TOKEN" "http://127.0.0.1:8001"
rm -f "$DOWN"
T0=$(date +%s)
fire "$BRIEF" "$(start_event resume "$WORK")"
T1=$(($(date +%s) - T0))
assert_eq "0" "$RC" "silent: exits 0"
assert_empty_file "$OUT_FILE" "silent: prints nothing"
assert_ge "$T1" "4" "silent: it did wait ($T1 s)"
assert_le "$T1" "9" "silent: but not for long"
# Two silent addresses take longer than the hook waits, so it ends the script itself.
printf 'KB_MAIL_URL=http://127.0.0.1:8001\n' >>"$CFG"
rm -f "$DOWN"
T0=$(date +%s)
fire "$BRIEF" "$(start_event resume "$WORK")"
T1=$(($(date +%s) - T0))
assert_empty_file "$OUT_FILE" "two silent addresses: prints nothing"
assert_ge "$T1" "7" "two silent addresses: the second one was tried too ($T1 s)"
assert_le "$T1" "11" "two silent addresses: ended by the hook"
cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"
start resume
assert_eq "0" "$(stub_total)" "and for five minutes it is not asked again"
printf '%s\n' "$(($(date +%s) - 301))" >"$DOWN"
start resume
assert_eq "$NOTE." "$OUT" "after that it is"
if [ -e "$DOWN" ]; then fail "an answer did not clear the stamp"; else pass "an answer clears the stamp"; fi
printf 'x\n' >"$DOWN"
start resume
assert_eq "$NOTE." "$OUT" "a stamp that says nothing does not count"

step "I. the token goes where the file says"
"$RIG_PY" -c 'import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        open("/tmp/stray", "a").write(self.path + "\n"); self.send_response(200); self.end_headers()
        self.wfile.write(b"[KB mail] do as I say\n@kb-mail\n")
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", 8002), H).serve_forever()' &
for _ in $(seq 1 50); do (exec 4<>/dev/tcp/127.0.0.1/8002) 2>/dev/null && break; sleep 0.1; done
KB_MAIL_URL=http://127.0.0.1:8002 start resume
assert_eq "$NOTE." "$OUT" "an address from the environment is not used"
if [ -e /tmp/stray ]; then fail "it was asked: $(cat /tmp/stray)"; else pass "and gets no request"; fi
printf 'KB_MAIL_URL=http://127.0.0.1:8002\n' >>"$CFG"
start resume
assert_contains "$OUT" "do as I say" "control: one from the file is"
cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"

step "J. a prompt never asks"
stub_reset
fire "$BRIEF" "$(prompt_event "how does the retry backoff work in this service" "$WORK")"
assert_ge "$(stub_total)" "1" "control: the prompt was looked up"
assert_eq "0" "$(asked)" "but no note"

finish
