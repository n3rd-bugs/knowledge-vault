#!/usr/bin/env bash
# IMAGE: nojq
# CASE: the user's own hook in ONE settings.json entry with the KB's
# PINS: an install takes out the KB's own hooks and nothing else, whatever the order inside
#       the entry. It used to look at the first hook of an entry only: with ours in front it
#       deleted the user's command behind it, with the user's in front it kept the whole
#       entry and added a second dispatcher, so every event ran twice (two searches, two
#       injected blocks). Case 03 gives the user's hook an entry of its own, so it never saw
#       this. Both JSON tools, the same bytes.
. /rig/lib.sh

new_home "shared entry"
DISPATCH="$HOOKS/kb-hook-dispatch.sh"
EVENTS="PreCompact SessionEnd SessionStart UserPromptSubmit PreToolUse Stop"

seed() {
  rm -rf "$HOME/.claude" # a jq that an earlier run left beside the hooks must not help
  mkdir -p "$HOME/.claude"
  "$RIG_JQ" -n --arg d "$DISPATCH" --arg old "$HOOKS/notify-complete.sh" '
    def cmd($c): {type:"command",command:$c};
    {hooks:{
      Stop:[{matcher:"",hooks:[cmd($d+" Stop"),cmd("say done")]}],
      UserPromptSubmit:[{matcher:"",hooks:[cmd("log prompt"),cmd($d+" UserPromptSubmit")]}],
      SessionEnd:[{matcher:"",hooks:[cmd("tidy"),
        (cmd("C:\\Program Files\\Git\\bin\\bash.exe")+{args:[$d,"SessionEnd"]}),cmd("backup"),cmd($old)]}],
      PreCompact:[{matcher:"",hooks:[cmd($d+" PreCompact")]}]}}' >"$SETTINGS"
}
all_of() { # <event> -> every command of the event, in order; the dispatcher as DISPATCH
  "$RIG_JQ" -r --arg e "$1" --arg d "$DISPATCH" '[.hooks[$e][].hooks[]
    | if (.args[0]? // "") == $d or (.command | startswith($d + " ")) then "DISPATCH" else .command end]
    | join(" + ")' "$SETTINGS"
}

for tool in jq python3; do
  step "$tool: the user's hooks stay, the dispatcher stands there once"
  seed
  if [ "$tool" = jq ]; then export KB_JQ="$RIG_JQ"; else unset KB_JQ; fi
  for run in first second third; do
    install_hooks >"$HOME/out.txt" 2>&1
    assert_eq "0" "$?" "$run install exits 0"
  done
  if [ "$tool" = jq ]; then want="json:     jq ("; else want="python3 fallback"; fi
  assert_contains "$(cat "$HOME/out.txt")" "$want" "and used $tool"
  assert_eq "say done + DISPATCH" "$(all_of Stop)" "Stop: ours was in front"
  assert_eq "log prompt + DISPATCH" "$(all_of UserPromptSubmit)" "UserPromptSubmit: ours was behind"
  assert_eq "tidy + backup + DISPATCH" "$(all_of SessionEnd)" "SessionEnd: ours in the Windows form, and one of 2026-07"
  assert_eq "DISPATCH" "$(all_of PreCompact)" "PreCompact: an entry that was ours alone is gone"
  cp "$SETTINGS" "$HOME/settings.$tool.json"
done
if cmp -s "$HOME/settings.jq.json" "$HOME/settings.python3.json"; then
  pass "both tools wrote the same bytes"
else
  fail "the tools disagree: $(diff "$HOME/settings.jq.json" "$HOME/settings.python3.json" | head -5)"
fi

step "and the dispatcher that is left really runs the event, once"
cfg_rest
stub_reset
WORK="$HOME/work/shared"
mkdir -p "$WORK"
for ev in $EVENTS; do
  N=$("$RIG_JQ" -r --arg e "$ev" --arg c "$DISPATCH $ev" '[.hooks[$e][].hooks[] | select(.command == $c)] | length' "$SETTINGS")
  assert_eq "1" "$N" "$ev"
done
printf '%s' "$(prompt_event "how does the chunk offset resume after a failure" "$WORK")" | "$DISPATCH" UserPromptSubmit >"$HOME/ctx.txt"
assert_eq "1" "$(grep -c 'KB recall' "$HOME/ctx.txt")" "one recall block"

finish
