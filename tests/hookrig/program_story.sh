# shellcheck shell=bash
# The story of cases 87 and 88: the conversations that programs hold, each in a folder of its own.
# Claude Code notes with every prompt where it came from (`turnOrigin`, since December 2026).

talk() { # <session> <folder, as Claude Code writes it> <who sent each prompt>[@<and in which folder>]...
  mkdir -p "$PROJECTS/-talks"
  "$RIG_PY" - "$PROJECTS/-talks/$1.jsonl" "$@" <<'EOF'
import json, sys
path, sid, cwd, senders = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
NOTICE = {"origin": {"kind": "task-notification", "producer": "session-task"}}
RESULT = {"message": {"role": "user", "content": [{"tool_use_id": "t1", "type": "tool_result", "content": "\"turnOrigin\":\"human\""}]}}
KINDS = {
    "unmarked": {},  # a person, as Claude Code wrote it before it had the mark
    "summary": {"isCompactSummary": True},  # after a compaction
    "notice": NOTICE,  # a task that is done
    "result": RESULT,
    # what a person says without a prompt: typed while Claude works (old and new), an answer in a dialog
    "queued": {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "Wait"}},
    "marked": {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"id": "1", "kind": "human"}}},
    "refusal": RESULT | {"toolUseResult": {"userFeedback": "Not in this folder"}},
    "session": {"isMeta": True, "origin": {"kind": "peer"}, "turnOrigin": "peer"},  # another session wrote
    "answer": RESULT | {"toolUseResult": {"questions": [{"question": "Who?"}], "answers": {"Who?": "Only me"}}},
}
with open(path, "ab") as fh:
    for i, sender in enumerate(senders):
        sender, _, there = sender.partition("@")
        cwd = there or cwd
        rec = {"type": "user", "sessionId": sid, "timestamp": f"2099-01-01T00:00:{i:02d}.000Z", "cwd": cwd,
               "entrypoint": "sdk-cli", "message": {"role": "user", "content": f"prompt {i} of {sid}"}}
        rec |= KINDS.get(sender, {"turnOrigin": sender})
        fh.write(json.dumps(rec, separators=(",", ":")).encode() + b"\n")
EOF
  touch -d @1700000000 "$PROJECTS/-talks/$1.jsonl" # long outside the sweep's quiet window
}
sweep() { # [option...] -- one run, --auto unless told otherwise
  OUT=$("$HOOKS/kb-flush-backfill.sh" "${@:---auto}" 2>&1)
  RC=$?
}
said() { sed -n "s/.* $1=\([0-9]*\).*/\1/p" "$ST/.sweep-last"; } # <counter of the last run>
fails() { sed -n 's/^fails=\([0-9]*\).*/\1/p' "$ST/$1.sweep"; }
tried() { sed -n 's/.* last=\([0-9]*\).*/\1/p' "$ST/$1.sweep"; }
row() { "$HOOKS/kb-flush-backfill.sh" >"$HOME/table" 2>&1; awk -v s="$1" '$2 == s { print $6 }' "$HOME/table"; }
why() { awk -v s="$1" 'hit { print; exit } $2 == s { hit = 1 }' "$HOME/table"; } # after row()
sent_as() { stub_field ".session_uri==\"session:$1\"" .project | sort -u | tr '\n' ' '; }
asks() { log_count "flush $1 NEEDS TOKEN"; }
skips() { log_count "flush skip: a program held .* sid=$(printf '%s' "$1" | cut -c1-8)"; }
told() { fire "$HOOKS/kb-session-brief.sh" "$(start_event startup "$HOME/work")"; } # what a new session reads
# A change is seen by its time, and bash 3.2 looks at whole seconds.
later() { sleep 1.1; }

program_story() { # <name of the box> <the folder of folders> <the same, as Claude Code writes it, with its last slash>
  new_home "$(printf '%s' "$1" | tr -c 'a-z0-9' '-')"
  "${BOX:-:}"
  local at="$2" as="$3" s
  stub_reset
  install_hooks >/dev/null 2>&1
  ST="$HOOKS/state"
  PROJECTS="$HOME/.claude/projects"
  mkdir -p "$ST" "$at/kept/R05-F1" "$at/talk" "$at/R01-F4"
  printf '2000-01-01T00:00:00Z\n' >"$ST/.checkpoints-trusted-since"
  printf '# REMOTE\nKB_REST_URL=%s\n' "$STUB" | write_cfg # no shared token
  printf 'KB_TOKEN_ACME=%s\n' "$RIG_TOKEN" >"$HOME/.claude/kb-tokens.env"
  chmod 600 "$HOME/.claude/kb-tokens.env"

  step "$1: a program's conversation in a folder that is no project is left out, and nobody is asked for a token"
  talk s-judge "${as}R01-F1" sdk result sdk
  talk s-task "${as}R01-F2" sdk notice task_notification summary session sdk
  talk s-long "${as}critic" sdk # refused 19 times by the hooks before
  printf 'critic\tfiring\n' >"$ST/s-long.project"
  printf 'fails=19 last=1 verdict=refused\n' >"$ST/s-long.sweep"
  printf '%s flush critic NEEDS TOKEN: no KB_TOKEN_CRITIC ev=Backfill sid=s-long\n' "$(date +%FT%T%z)" >>"$LOGF"
  printf '%s backfill s-long critic refused base=0 size=1 sent=0 took=4s -- NEEDS TOKEN: no KB_TOKEN_CRITIC\n' "$(date +%FT%T%z)" >>"$LOGF"
  told
  assert_contains "$OUT" "NEEDS TOKEN: no KB_TOKEN_CRITIC" "before the change a new session is told to make a token"
  talk s-folder "${as}R01-F4" sdk
  sweep
  assert_eq "0/" "$RC/$OUT" "the run ends well and says nothing"
  assert_eq "0 0" "$(said stalled) $(said failed)" "nothing is stalled, nothing failed"
  for s in s-judge s-task s-long s-folder; do assert_eq "1 left-out 0" "$(skips "$s") $(row "$s") $(fails "$s")" "left out: $s"; done
  assert_eq "0" "$(log_count 'backfill .* left-out')" "one line for each is enough"
  assert_eq "2 0" "$(log_count 'NEEDS TOKEN') $(stub_count '.path=="/api/ingest-session"')" "no token is asked for, and nothing went out"
  told
  assert_not_contains "$OUT" "TOKEN" "nor is a new session told to make one, whatever was logged before"
  row s-judge >/dev/null
  assert_contains "$(why s-judge)" 'kb_setup(project="r01-f1")' "the table says how it would be sent"
  assert_file_contains "$HOME/table" "4 left out" "...and counts them"
  sweep
  assert_eq "1 1 1" "$(skips s-judge) $(skips s-task) $(skips s-long)" "the next run does not ask again"

  step "$1: with a person, a repository or no mark it is asked for, and counted after six runs"
  git init -q "$at/globex"
  git init -q "$at/initech"
  talk s-person "${as}R01-F1" human # in the folder of a judge
  talk s-mixed "${as}R02-F1" sdk human
  talk s-older "${as}R02-F2" unmarked sdk
  talk s-typed "${as}R02-F3" sdk queued
  talk s-later "${as}R02-F5" sdk marked
  talk s-dialog "${as}R02-F6" sdk answer
  talk s-twice "${as}R02-F7" sdk
  mkdir -p "$PROJECTS/-other"
  cp "$PROJECTS/-talks/s-twice.jsonl" "$PROJECTS/-other/s-twice.jsonl" # resumed in another folder, by a person
  touch -d @1700000000 "$PROJECTS/-other/s-twice.jsonl"
  talk s-twice "${as}R02-F7" human
  talk s-phone "${as}R02-F8" sdk peer
  talk s-refused "${as}R02-F9" sdk refusal
  talk s-repo "${as}globex" sdk
  talk s-moved "${as}R02-F4" sdk "sdk@${as}initech" # the hook files it under that repository
  for s in person mixed older typed later dialog twice phone refused repo moved; do printf 'fails=5 last=1 verdict=refused\n' >"$ST/s-$s.sweep"; done
  sweep
  for s in r01-f1 r02-f1 r02-f2 r02-f3 r02-f5 r02-f6 r02-f7 r02-f8 r02-f9 globex initech; do assert_eq "1" "$(asks "$s")" "a token is asked for: $s"; done
  assert_eq "11 0" "$(said stalled) $(skips s-twice)" "all eleven are counted"
  sweep --push --project globex
  assert_eq "11 7" "$(said stalled) $(fails s-repo)" "a run for one project counts the others too"

  step "$1: the count comes down when nothing is left to send"
  later
  printf 0 >"$ST/s-typed.offset" # an event of its own, whose upload the KB refused
  sweep --status
  assert_contains "$OUT" "stalled    : 11 session(s)" "a checkpoint of 0 is no progress"
  printf 'KB_TOKEN_R01_F1=%s\n' "$RIG_TOKEN" >>"$HOME/.claude/kb-tokens.env"
  KB_SWEEP_INTERVAL=0 fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$PROJECTS/-talks/s-person.jsonl" "$at/talk" s-person PreCompact)"
  wait_log "flush r01-f1 ok bytes=.* sid=s-person" 60 || fail "never sent: $(tail -2 "$LOGF" | tr '\n' '|')"
  talk s-person "${as}R01-F1" human # and it goes on
  sweep --status
  assert_contains "$OUT" "stalled    : 10 session(s)" "one was sent by an event of its own: what it said since is no old failure"
  s=$(tried s-older)
  sweep
  assert_eq "10 0 1" "$(said stalled) $(fails s-person) $(said pushed | sed 's/^[1-9][0-9]*$/1/')" "...and goes out at once"
  assert_eq "7 8" "$(fails s-older) $(fails s-repo)" "a new token: the others were tried again, without waiting six hours"
  assert_eq "$s" "$(tried s-older)" "...which does not put off their next regular try"
  assert_eq "r01-f1 " "$(sent_as s-judge)" "there is a token of that name now: the judge's went out as well"
  sweep --seed s-mixed current
  printf 'fails=3 last=1 verdict=refused\n' >"$ST/s-judge.sweep" # under the threshold counts from one again too
  sweep
  assert_eq "9 0 0" "$(said stalled) $(fails s-mixed) $(fails s-judge)" "one was settled with --seed"
  for s in older later dialog phone refused moved; do rm -f "$PROJECTS/-talks/s-$s.jsonl"; done
  rm -f "$PROJECTS"/-*/s-twice.jsonl
  sweep --status
  assert_contains "$OUT" "stalled    : 2 session(s)" "seven lost their transcripts: --status does not count them"
  assert_eq "7" "$(fails s-older)" "...and writes nothing"
  printf '%s flush r02-f2 NEEDS TOKEN: no KB_TOKEN_GONE ev=Stop sid=s-older\n' "$(date +%FT%T%z)" >>"$LOGF"
  told
  assert_contains "$OUT" "KB_TOKEN_GONE" "until the next run a new session is told of the last refusal"
  sweep
  assert_eq "2 0" "$(said stalled) $(fails s-older)" "nor does the next run"
  assert_eq "1" "$(log_count 'backfill s-older flush skip: nothing of it is left to send')" "...which says so once in the log"
  told
  assert_not_contains "$OUT" "KB_TOKEN_GONE" "...and then no more: that session is gone"
  s=$(printf '%s\n' "$OUT" | grep '^\[KB sweep\]')
  assert_contains "$s" "2 transcript(s) STALLED" "a new session is told about the two"
  assert_contains "$s" "globex (s-repo)" "...by name"
  assert_contains "$s" "r02-f3 (s-typed)" "...both of them"
  assert_not_contains "$s" "more" "...and about no other"

  step "$1: what was left out is asked again after a change or a week, and after all the others"
  assert_eq "2 2" "$(skips s-task) $(skips s-long)" "the new token was a change: asked again, once"
  later
  printf 'acme\n' >"$at/R01-F4/.kbproject"
  sweep
  assert_eq "2 acme " "$(skips s-task) $(sent_as s-folder)" "the folder of one has become a project: sent under that name"
  later
  touch "$HOOKS/flush-session-to-kb.sh"
  sweep
  assert_eq "3 3" "$(skips s-task) $(skips s-long)" "a new hook is a change for all"
  assert_eq "" "$(cat "$ST/s-long.project")" "what is left out keeps no name"
  mkdir -p "$at/critic"
  talk s-long "${as}critic" human # a person goes on with it, and the file has the time of before
  sweep
  assert_eq "3 1" "$(skips s-task) $(asks critic | sed 's/^2$/1/')" "a person's word in it: now a token is asked for"
  assert_eq "1" "$(fails s-long)" "...and that is the first failure of a new count"
  talk s-half "${as}R01-F5" sdk sdk
  sweep
  s=$(head -n1 "$PROJECTS/-talks/s-half.jsonl" | wc -c)
  assert_eq "1 left-out" "$(skips s-half) $(row s-half)" "a new one is left out..."
  sweep --seed s-half "$((s))"
  assert_eq "ready" "$(row s-half)" "...but not the rest of it once a part counts as sent"
  sweep --push --project r01-f2
  assert_eq "4" "$(skips s-task)" "--push asks in any case"
  KB_FLUSH_PROGRAM=1 KB_SWEEP_INTERVAL=0 fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$PROJECTS/-talks/s-task.jsonl" "$at/R01-F2" s-task SessionEnd)"
  settle
  assert_eq "4 1" "$(skips s-task) $(asks r01-f2)" "only the sweep's own firing is answered so"
  talk s-late "${as}R03-F2" human
  printf 'fails=5 last=1 verdict=refused\n' >"$ST/s-late.sweep"
  {
    sed -n 1,2p "$HOOKS/flush-session-to-kb.sh"
    printf 'bash "%s" "$@"\nsleep 1.1\nprintf "KB_TOKEN_R03_F2=%s\\n" >>"%s"\n' "$HOOKS/flush-session-to-kb.sh" "$RIG_TOKEN" "$HOME/.claude/kb-tokens.env"
  } >"$HOME/token-comes.sh"
  KB_BACKFILL_HOOK="$HOME/token-comes.sh" sweep --push --project r03-f2
  sweep
  assert_eq "1 r03-f2 " "$(asks r03-f2) $(sent_as s-late)" "a token that came while the hook answered is seen at the next run"
  pin_sweep_clock "$(($(date +%s) + 604800))"
  talk s-new "${as}R03-F1" human
  touch "$PROJECTS/-talks/s-new.jsonl" # younger than the one that is asked again
  s=$(fails s-repo)
  KB_SWEEP_MAX_TRANSCRIPTS=3 sweep
  assert_eq "1 $s 5" "$(asks r03-f1) $(fails s-repo) $(skips s-task)" "a week later there is room for three: the new ones go first"
  KB_SWEEP_MAX_TRANSCRIPTS=5 sweep
  assert_eq "$((s + 1)) 5" "$(fails s-repo) $(skips s-task)" "...then the old failures"
  sweep
  assert_eq "6" "$(skips s-task)" "...and what was left out at the end"
  unpin_sweep_clock

  step "$1: a .kbproject above it, or a machine with a token for everything, and it is sent"
  printf 'acme\n' >"$at/kept/.kbproject"
  talk s-kept "${as}kept${3##*[!/\\]}R05-F1" sdk
  sweep
  assert_eq "acme " "$(sent_as s-kept)" "sent under the name that the file gives"
  later
  cfg_rest
  sweep
  assert_eq "r01-f2 " "$(sent_as s-task)" "with a shared token none stays behind"
}
