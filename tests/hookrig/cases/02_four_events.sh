#!/usr/bin/env bash
# CASE: SIX hook events, ONE dispatcher
# PINS: install.sh registers exactly SIX Claude Code events, every one wired to
#       kb-hook-dispatch.sh with the event name as its argument. ONE hook per
#       event is load-bearing, not style: Claude Code on Windows loses stdin
#       when several hooks share an event (GH #77078, KB 14508) — the dispatcher
#       reads the event once and fans the bytes out itself, so the per-script
#       entries this case used to pin (item 1152) are exactly the bug.
# ALSO PINS: the SessionStart entry names every kind of start, because a resumed,
#       compacted or forked session is told about its session mail again (case 50),
#       and the PreToolUse entry only the two tools that open a dialog, while the other
#       four carry the empty matcher. The brief hook itself keeps the pre-brief to
#       startup and clear.
. /rig/lib.sh

new_home four
install_hooks >/dev/null

step "settings.json wires exactly the six events"
KEYS=$(jq -r '.hooks | keys | join(",")' "$SETTINGS")
assert_eq "PreCompact,PreToolUse,SessionEnd,SessionStart,Stop,UserPromptSubmit" "$KEYS" "exactly six event keys"
assert_eq "6" "$(jq -r '.hooks | length' "$SETTINGS")" "no seventh event registered"

DISPATCH="$HOOKS/kb-hook-dispatch.sh"

step "every event carries exactly ONE entry: the dispatcher with the event name"
for ev in PreCompact PreToolUse SessionEnd SessionStart Stop UserPromptSubmit; do
  assert_eq "1" "$(jq -r --arg e "$ev" '.hooks[$e] | length' "$SETTINGS")" "$ev entry count is ONE"
  assert_eq "1" "$(jq -r --arg e "$ev" '.hooks[$e][0].hooks | length' "$SETTINGS")" "$ev inner hook count is ONE"
  assert_eq "$DISPATCH $ev" "$(jq -r --arg e "$ev" '.hooks[$e][0].hooks[0].command' "$SETTINGS")" "$ev -> dispatcher with event arg"
  assert_eq "command" "$(jq -r --arg e "$ev" '.hooks[$e][0].hooks[0].type' "$SETTINGS")" "$ev entry is type=command"
done
assert_eq "startup|clear|resume|compact|fork" "$(jq -r '.hooks.SessionStart[0].matcher' "$SETTINGS")" "SessionStart matcher names every kind of start"
assert_eq "" "$(jq -r '.hooks.UserPromptSubmit[0].matcher' "$SETTINGS")" "UserPromptSubmit matcher is empty (self-filters)"
assert_eq "AskUserQuestion|ExitPlanMode" "$(jq -r '.hooks.PreToolUse[0].matcher' "$SETTINGS")" "PreToolUse matcher names the tools with a dialog: any other tool would wait for the hook"

step "timeouts are declared (a hook Claude Code cannot bound would stall a session)"
assert_eq "15" "$(jq -r '.hooks.PreCompact[0].hooks[0].timeout' "$SETTINGS")" "PreCompact timeout 15s"
assert_eq "15" "$(jq -r '.hooks.SessionEnd[0].hooks[0].timeout' "$SETTINGS")" "SessionEnd timeout 15s"
# The SEARCH events must EXCEED the brief's own 30s budget or Claude Code kills
# the hook first and the internal ceiling is dead code. UserPromptSubmit is 40:
# turn-start's 5 rides in front of the brief's 35 behind the one dispatcher.
assert_eq "35" "$(jq -r '.hooks.SessionStart[0].hooks[0].timeout' "$SETTINGS")" "SessionStart timeout 35s"
assert_eq "40" "$(jq -r '.hooks.UserPromptSubmit[0].hooks[0].timeout' "$SETTINGS")" "UserPromptSubmit timeout 40s"
assert_eq "15" "$(jq -r '.hooks.Stop[0].hooks[0].timeout' "$SETTINGS")" "Stop timeout 15s"
assert_eq "10" "$(jq -r '.hooks.PreToolUse[0].hooks[0].timeout' "$SETTINGS")" "PreToolUse timeout 10s"

step "the dispatcher and every script it fans out to are installed"
for f in kb-hook-dispatch.sh flush-session-to-kb.sh kb-session-brief.sh kb-mcp-call.sh kb-mail.sh; do
  if [ -x "$HOOKS/$f" ]; then pass "$f installed +x"; else fail "$f missing or not executable"; fi
done

step "SIX distinct command strings — one per event, all the same dispatcher"
N=$(jq -r '[.hooks[][].hooks[0].command] | unique | length' "$SETTINGS")
assert_eq "6" "$N" "six events, six dispatcher+event strings"
N=$(jq -r '[.hooks[][].hooks[0].command | split(" ")[0]] | unique | length' "$SETTINGS")
assert_eq "1" "$N" "…and exactly ONE underlying script"

finish
