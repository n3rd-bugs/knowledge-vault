#!/usr/bin/env bash
# CASE: whoever follows the one line that every guide has for stopping the hooks gets silence.
# PINS: the command is taken out of SKILL.md and run as it stands there. The other guides say the
#   same words (tests/test_tools_setup.py). After it:
#   * none of the six events, no run of the sweep's timer and no update reaches the KB, and
#     nothing comes into a session;
#   * the unit of the timer ends with 0: a stopped machine is no failed unit every half hour;
#   * once the file is back, the sweep sends the session from in between, as the text says, but
#     not one that was seeded as sent before that (REFERENCE.md).
. /rig/lib.sh

new_home "a stopped machine"
stub_reset
cat >"$HOME/bin/systemctl" <<'EOS'
#!/usr/bin/env bash
case "$*" in *is-system-running*) echo running ;; esac
exit 0
EOS
chmod +x "$HOME/bin/systemctl"
cfg_rest
install_hooks >/dev/null
UNIT="$HOME/.config/systemd/user/kb-flush-sweep.service"
EXEC=$(sed -n 's/^ExecStart=//p' "$UNIT")
WORK="$HOME/work/acme-api"
mkdir -p "$WORK" "$HOME/.claude/projects/-acme-api"

session() { # <sid> -- a session of this project that went quiet ten minutes ago
  T="$HOME/.claude/projects/-acme-api/$1.jsonl"
  mk_transcript "$T" 20 "$1"
  "$RIG_JQ" -c --arg c "$WORK" '. + {cwd: $c}' "$T" >"$T.t" && mv "$T.t" "$T"
  touch -d '10 minutes ago' "$T"
}
timer_fires() { # as systemd runs the unit: nothing of this shell but HOME
  env -i HOME="$HOME" PATH="$HOME/bin:$RIG_BASEPATH" bash -c "$EXEC" >/dev/null 2>&1
  assert_eq "0" "$?" "the unit of the timer ends with 0"
}
every_event() { # <sid> -> OUT_ALL, what came into the session
  OUT_ALL=""
  for ev in SessionStart UserPromptSubmit PreToolUse Stop PreCompact SessionEnd; do
    case "$ev" in
      SessionStart) E=$(start_event startup "$WORK") ;;
      UserPromptSubmit) E=$(prompt_event "why does the gateway return 504 after the deploy" "$WORK") ;;
      *) E=$(flush_event "$T" "$WORK" "$1" "$ev") ;;
    esac
    OUT_ALL="$OUT_ALL$(printf '%s' "$E" | bash "$HOOKS/kb-hook-dispatch.sh" "$ev" 2>/dev/null)"
  done
}
ingested() { stub_count ".path==\"/api/ingest-session\" and .session_uri==\"session:$1\""; }

step "before: the events and the timer reach the KB"
session with-hooks
every_event with-hooks
wait_stub 3
settle
assert_ge "$(ingested with-hooks)" 1 "a session was sent"
assert_ge "$(stub_count '.path=="/api/recall"')" 1 "a prompt was looked up"
assert_ne "" "$OUT_ALL" "something came into the session"
session killed
timer_fires
wait_stub 1
settle
assert_ge "$(ingested killed)" 1 "the timer's sweep sent a session that no event had named"

step "the line of the guide"
CMD=$(tr '\n' ' ' <"$SKILL/SKILL.md" | sed -n 's/.*To stop the hooks, move their settings away: `\([^`]*\)`.*/\1/p')
note "it says: ${CMD:-nothing that can be run}"
assert_ne "" "$CMD" "SKILL.md names the command"
bash -c "$CMD"
stub_reset

step "after: silence"
session in-between
every_event in-between
timer_fires
bash "$HOOKS/update.sh" --auto >/dev/null 2>&1
assert_eq "0" "$?" "an update by itself ends quietly"
session kept-out
timer_fires
settle
assert_eq "0" "$(stub_total)" "no request reached the KB"
assert_eq "" "$OUT_ALL" "and nothing came into the session"

step "the file is back"
"$HOOKS/kb-flush-backfill.sh" --seed kept-out current >/dev/null 2>&1
assert_eq "0" "$?" "a session can be kept out while the hooks are stopped"
mv "$CFG.off" "$CFG"
timer_fires
wait_stub 1
settle
assert_ge "$(ingested in-between)" 1 "the session from in between is sent"
assert_eq "0" "$(ingested kept-out)" "the one that was kept out is not"

finish
