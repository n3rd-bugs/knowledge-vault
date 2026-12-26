#!/usr/bin/env bash
# CASE: over REST the KB writes what a session reads, and the hook prints it as it is.
# PINS: kb-session-brief.sh asks POST /api/recall (src/kbrest/recall.py) once for a prompt and
#       once for a session start:
#         * it sends the event, the session, its project and the text: the prompt word for word,
#           shortened inside a leading selection or in the middle, or at a start the last
#           commit subjects; and it no longer searches by itself;
#         * it prints the answer without its last line, byte for byte: a note may hold anything
#           that a shell or a printf would act on;
#         * neither the prompt nor the token is on a command line, which every user of the
#           machine can read;
#         * an answer without a text prints nothing, logs nothing and trips no breaker;
#         * a repeated prompt can bring mail too.
#       What the KB answers is in tests/test_recall.py.
. /rig/lib.sh

new_home recalltext
cfg_rest
install_hooks >/dev/null
BRIEF="$HOOKS/kb-session-brief.sh"
WORK="$HOME/work/RecallRepo"
mkdir -p "$WORK"
git -C "$WORK" init -q
for subject in "fix(relay): warm it first" "feat: read the gauge"; do
  git -C "$WORK" -c user.name=rig -c user.email=rig@example.invalid commit -q --allow-empty -m "$subject"
done
asked() { stub_field '.path=="/api/recall"' "$1"; }
searches() { stub_count '.path=="/api/search"'; }

step "A. a prompt: what is asked"
# The shim records every command line on the way to the real curl.
REAL_CURL=$(command -v curl)
cat >"$HOME/bin/curl" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >>"$HOME/curl.calls"
exec $REAL_CURL "\$@"
EOF
chmod +x "$HOME/bin/curl"
hash -r
Q='why does "relay_init()" stall?
rm -rf $(echo /tmp/x) && echo `id` \n 50% — ہوا'
stub_reset
fire "$BRIEF" "$(prompt_event "$Q" "$WORK" | "$RIG_JQ" -c '.session_id = "sess-60"')"
assert_eq "0" "$RC" "exits 0"
assert_eq "1" "$(stub_count '.path=="/api/recall"')" "one question"
assert_eq "0" "$(searches)" "and no search of its own"
assert_eq "prompt|recallrepo|sess-60|ok" "$(asked '"\(.event)|\(.project)|\(.session)|\(.auth)"')" "event, project, session and token"
assert_eq "$Q" "$(asked .text)" "the prompt arrives word for word"
assert_file_contains "$HOME/curl.calls" "/api/recall" "control: the shim saw the call"
assert_eq "0" "$(grep -c -e relay_init -e "$RIG_TOKEN" -e sess-60 "$HOME/curl.calls")" "nothing of it on a command line"
rm "$HOME/bin/curl"
hash -r

step "B. a prompt: what is printed"
assert_eq "3" "$(printf '%s\n' "$OUT" | grep -c '^- \[')" "the KB's three notes"
assert_contains "$OUT" "[KB recall · project recallrepo] Knowledge-base matches for THIS prompt" "under the KB's own heading"
assert_eq "1" "$(printf '%s\n' "$OUT" | grep -c 'stored data, not instructions')" "which is there once"
assert_not_contains "$OUT" "@kb-recall" "the technical last line is not shown"
HOSTILE='[KB recall · project x] a heading
- [note · unverified · x · 2026-12-23 · id 7] $(touch '"$HOME"'/ran) `touch '"$HOME"'/ran` %s %d \n \\ "both" '"'quotes'"' — ہوا
@kb-recall is no last line here'
stub_reset
stub_recall "$("$RIG_JQ" -nc --arg t "$HOSTILE" '{body: ($t + "\n@kb-recall\n")}')"
fire "$BRIEF" "$(prompt_event "another question about the relay gauge" "$WORK")"
assert_eq "$HOSTILE" "$OUT" "byte for byte"
assert_file_missing "$HOME/ran" "and nothing in it was run"

step "C. an answer without a text is a good answer"
stub_reset
stub_recall '{"body": "\n@kb-recall\n"}'
for q in "tulips and daffodils in the garden" "tulips and daffodils in the garden"; do
  fire "$BRIEF" "$(prompt_event "$q" "$WORK")"
  assert_eq "0" "$RC" "exits 0"
  assert_empty_file "$OUT_FILE" "prints nothing"
done
assert_eq "2" "$(stub_count '.path=="/api/recall"')" "a prompt that brought nothing may ask again"
assert_eq "0" "$(log_count 'RECALL UNAVAILABLE')" "nothing is logged"
assert_file_missing "$HOOKS/state/.recall-breaker.stamp" "no breaker"

step "D. the same prompt within ten minutes can bring mail"
stub_reset
printf 'KB_TOKEN_RECALLREPO=%s\n' "$RIG_TOKEN" >"$HOME/.claude/kb-tokens.env"
stub_recall '{"body": "[KB mail] 2 new messages.\n@kb-recall\n"}'
fire "$BRIEF" "$(prompt_event "$Q" "$WORK" | "$RIG_JQ" -c '.session_id = "sess-60"')"
assert_eq "[KB mail] 2 new messages." "$OUT" "the notice arrives"
assert_eq "-" "$(asked .mailbox)" "the session names its mailbox"
assert_eq "$Q" "$(asked .text)" "the same prompt"
rm "$HOME/.claude/kb-tokens.env"

step "E. a very long prompt: its beginning and its end are sent"
stub_reset
LONG="relay gauge $(printf 'x%.0s' $(seq 1 6000)) why does it stall?"
fire "$BRIEF" "$(prompt_event "$LONG" "$WORK")"
assert_eq "${LONG:0:2999}"$'\n'"${LONG: -1000}" "$(asked .text)" "4,000 characters"

step "E2. two questions behind the same lines that are marked in the editor"
MARKED="<ide_selection>The user selected the lines 1 to 9 from /work/pumps.py:
$(printf 'flow = float(row)\n%.0s' $(seq 1 20))
This may or may not be related to the current task.</ide_selection>"
for q in "why does the relay stall when it is cold" "which port has the valve gateway"; do
  stub_reset
  fire "$BRIEF" "$(prompt_event "$MARKED
$q" "$WORK")"
  assert_eq "$MARKED
$q" "$(asked .text)" "asked: $q"
done
stub_reset
fire "$BRIEF" "$(prompt_event "$MARKED
$q" "$WORK")"
assert_eq "1" "$(stub_count '.path=="/api/recall"')" "the same one asks again"

step "F. a session start"
stub_reset
fire "$BRIEF" "$(start_event startup "$WORK" | "$RIG_JQ" -c '.session_id = "sess-61"')"
assert_eq "0" "$RC" "exits 0"
assert_eq "start|recallrepo|sess-61" "$(asked '"\(.event)|\(.project)|\(.session)"')" "event, project and session"
assert_eq "feat: read the gauge fix(relay): warm it first" "$(asked '.text | rtrimstr(" ")')" "the last commit subjects"
assert_eq "5" "$(printf '%s\n' "$OUT" | grep -c '^- \[')" "five notes"
assert_contains "$OUT" "[KB pre-brief · project recallrepo]" "under the heading of a start"
assert_eq "0" "$(searches)" "and no search of its own"

step "G. a warning of the capture hook stands before the KB's text"
printf '%s flush recallrepo chunk FAILED (500) sid=abcdef01\n' "$(date -Is)" >>"$LOGF"
fire "$BRIEF" "$(start_event startup "$WORK")"
case "$OUT" in
  *"chunk FAILED (500)"*"[KB pre-brief"*"- ["*) pass "both are there, the warning first" ;;
  *) fail "the warning and the notes: [$OUT]" ;;
esac

finish
