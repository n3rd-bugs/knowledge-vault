#!/usr/bin/env bash
# IMAGE: bash32
# CASE: every script of the skill runs on the bash that macOS ships.
# PINS: Apple ships bash 3.2 and nothing newer. Its parser knows less than the bash that
#       these scripts are written on: a `case` inside <( ... ) is a syntax error there, and a
#       hook with a syntax error does nothing at all and says so to nobody. Found on
#       2026-12-18 in kb-session-brief.sh, before it was published.
#         * every shipped script parses;
#         * installed and fired by the old bash, through the dispatcher: a start, a resume,
#           a prompt, a dialog, a turn's end and a capture do their work, with nothing on stderr;
#         * so do the sweep's table, kb-mail.sh and update.sh.
. /rig/lib.sh

new_home oldbash

step "the control: this is the old bash, and it cannot read what the rig's own can"
printf 'cat <(case 1 in 1) echo one ;; esac)\n' >"$HOME/newer.sh"
if bash -n "$HOME/newer.sh" 2>/dev/null; then pass "the rig's bash reads it"; else fail "the control line is wrong"; fi
export PATH="$HOME/bin:/opt/bash32:$RIG_BASEPATH"
assert_contains "$(bash -c 'echo "$BASH_VERSION"')" "3.2." "the scripts under test get bash 3.2"
if bash -n "$HOME/newer.sh" 2>/dev/null; then fail "bash 3.2 reads it too"; else pass "bash 3.2 does not"; fi

step "every script parses"
for f in "$SKILL"/*.sh; do
  if err=$(bash -n "$f" 2>&1); then pass "${f##*/}"; else fail "${f##*/}: $err"; fi
done

step "the installer"
WORK="$HOME/work/Loose Files"
mkdir -p "$WORK/deep"
printf 'Old Name\n' >"$WORK/.kbproject"
stub_reset
local_stub
cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"
printf 'KB_TOKEN_OLD_NAME=%s\n' "$RIG_TOKEN" >"$HOME/.claude/kb-tokens.env"
chmod 600 "$HOME/.claude/kb-tokens.env"
install_hooks >"$HOME/install.txt" 2>&1
assert_eq "0" "$?" "install.sh exits 0"
assert_not_contains "$(cat "$HOME/install.txt")" "syntax error" "without a syntax error"
assert_eq "PreCompact PreToolUse SessionEnd SessionStart Stop UserPromptSubmit" "$(jq -r '.hooks | keys | join(" ")' "$SETTINGS")" "every event is registered"

hook() { # <event> <json>: as Claude Code fires it
  printf '%s' "$2" | "$HOOKS/kb-hook-dispatch.sh" "$1" >"$HOME/out.txt" 2>"$HOME/err.txt"
  assert_eq "0|" "$?|$(cat "$HOME/err.txt")" "$1: exits 0 with nothing on stderr"
  OUT=$(cat "$HOME/out.txt")
}
NOTE="[KB mail] You can write to other sessions as old-name/rig."

step "a start, a resume and a prompt"
hook SessionStart "$(start_event startup "$WORK/deep")"
assert_contains "$OUT" "$NOTE" "startup: the note"
assert_contains "$OUT" "[KB pre-brief · project old-name]" "startup: the pre-brief"
hook SessionStart "$(start_event resume "$WORK/deep")"
assert_eq "$NOTE" "$OUT" "resume: the note alone"
hook UserPromptSubmit "$(prompt_event "How did we configure the tunnel for the other machine?" "$WORK/deep")"
assert_contains "$OUT" "[KB recall · project old-name]" "a prompt: the recall"
assert_contains "$OUT" "id 1002] REST hit 2 — text 2" "a prompt: down to its last note"
assert_not_contains "$OUT" "@kb-recall" "a prompt: without the technical line"
assert_eq "-" "$(stub_field '.path=="/api/recall" and .event=="prompt"' '.mailbox')" "a prompt: it names its mailbox"
hook SessionStart "$(start_event compact "$WORK/deep")"
assert_eq "$NOTE" "$OUT" "a compaction: the note alone"
assert_eq "1" "$(stub_count '.path=="/api/recall" and .event=="reset"')" "a compaction: the KB hears of it"
stub_recall '{"status": 404}'
hook UserPromptSubmit "$(prompt_event "Which machine did the old tunnel lead to?" "$WORK/deep")"
assert_contains "$OUT" "- [decision · kb-system · verified] REST hit 0" "a prompt to an older KB: the recall"

step "a turn's end and a capture"
T="$HOME/.claude/projects/p/sess-old.jsonl"
mkdir -p "$(dirname "$T")"
mk_transcript "$T" 12
stub_reset
hook Stop "$(flush_event "$T" "$WORK/deep" sess-old Stop)"
hook PreCompact "$(flush_event "$T" "$WORK/deep" sess-old PreCompact)"
wait_firing 0 60 || fail "the capture never finished"
assert_eq "$(wc -c <"$T" | tr -d ' ')" "$(read_offset)" "the capture sent everything"
# "firing": the fixture's records name no folder, so the event's folder decides.
assert_eq "old-name	firing" "$(cat "$HOOKS/state/sess-old.project")" "under the declared name"
assert_eq "old-name" "$(stub_field '.session_uri=="session:sess-old"' '.project' | sort -u)" "and told the KB so"

step "the push of a turn's end, with a note"
printf 'NTFY_URL=%s/push\nNTFY_TOPIC=rig\nNTFY_MACHINE=rigbox\n' "$STUB" >"$HOME/.claude/notify.env"
stub_reset
hook Stop "$(flush_event "$T" "$WORK/deep" sess-old Stop | "$RIG_JQ" -c '.last_assistant_message = "Is \"this\" right?"')"
for _ in $(seq 1 60); do [ "$(stub_count '.transport=="push"')" = 0 ] || break; sleep 0.1; done
assert_eq "Claude asks - deep @ rigbox" "$(stub_field '.transport=="push"' '.title')" "it names the session"
assert_contains "$(stub_field '.transport=="push"' '.text')" 'The copy failed: the disk "old" is full' "and says what came out"
assert_eq 'Is "this" right?' "$(stub_field '.path=="/api/mail/turn"' '.said')" "of what Claude said"
assert_eq "old-name" "$(stub_field '.path=="/api/mail/turn"' '.project')" "under the declared name"

step "the push about a dialog that stays open"
printf 'KB_TURN_NOTE=0\n' >>"$HOME/.claude/notify.env" # without the KB's words for it
export KB_DIALOG_SECONDS=1
dialog() { hook PreToolUse "$(flush_event "$T" "$WORK/deep" sess-old PreToolUse | "$RIG_JQ" -c --arg i "$1" '.tool_use_id = $i')"; }
stub_reset
dialog toolu_answered
assert_eq "" "$OUT" "the hook has no word for Claude Code"
printf '{"tool_use_id":"toolu_answered"}\n' >>"$T"
sleep 2
assert_eq "0" "$(stub_count '.transport=="push"')" "an answer in time: no push"
dialog toolu_open
for _ in $(seq 1 60); do [ "$(stub_count '.transport=="push"')" = 0 ] || break; sleep 0.1; done
assert_eq "Claude waits - deep @ rigbox" "$(stub_field '.transport=="push"' '.title')" "no answer: one push"
unset KB_DIALOG_SECONDS
rm -f "$HOME/.claude/notify.env"

step "the sweep's table, kb-mail.sh and update.sh"
bash "$HOOKS/kb-flush-backfill.sh" >"$HOME/table.txt" 2>"$HOME/err.txt"
assert_eq "0|" "$?|$(cat "$HOME/err.txt")" "the sweep: exits 0 with nothing on stderr"
assert_eq "1" "$(sweep_row_count "$HOME/table.txt" sess-old)" "and lists the session"
assert_eq "$NOTE" "$(cd "$WORK/deep" && bash "$HOOKS/kb-mail.sh" note 2>&1)" "kb-mail.sh note"
assert_contains "$(bash "$HOOKS/kb-mail.sh" --help 2>&1)" "inbox" "kb-mail.sh --help"
said=$(bash "$HOOKS/update.sh" --dry-run 2>&1)
assert_eq "0" "$?" "update.sh --dry-run exits 0"
assert_contains "$said" "fetched and verified" "and has fetched and verified every file"

finish
