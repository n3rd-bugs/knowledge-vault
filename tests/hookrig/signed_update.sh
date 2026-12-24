#!/usr/bin/env bash
# The story that cases 90 to 94 play on five kinds of machine: how a machine keeps its hooks up
# to date. A case makes the machine (new_home and what is special about it) and calls the story.
# The rules themselves are tested against the real server in tests/test_hook_update.py; here it
# is about the shell, the JSON tool and the way to detach that a machine happens to have.

KBSETUP="$HOME/.claude/kb-setup"
UPDATES="$HOOKS/state/.update"
KNOWN="$HOME/.claude/kb-trust/allowed_signers"

state() { sed -n "s/^$1=//p" "$UPDATES" 2>/dev/null; }
installed() { cat "$HOOKS/.setup-version" 2>/dev/null; }
all_hooks() { cat "$HOOKS"/*.sh | cksum; }

# A machine looks once in 20 hours; this lets it look now.
look_now() { sed 's/^checked=.*/checked=1/' "$UPDATES" >"$HOME/update.state" && cat "$HOME/update.state" >"$UPDATES"; }

start_session() { fire "$HOOKS/kb-session-brief.sh" "$(start_event "${1:-startup}" "$WORK")"; }

wait_update() { # what a session start began has ended
  local i=0
  while [ "$i" -lt 480 ]; do
    [ "$(state checked)" != 1 ] && [ ! -e "$KBSETUP/.update.lock" ] && return 0
    i=$((i + 1))
    sleep 0.25
  done
  fail "the update did not end in two minutes"
}

signed_update_story() {
  WORK="$HOME/work/story"
  mkdir -p "$WORK"
  echo story >"$WORK/.kbproject"
  stub_reset
  cfg_rest
  echo KB_SWEEP_INTERVAL=0 >>"$CFG"

  step "a KB that signs nothing: no key is learned, and updates are made by hand"
  OUT=$(KB_REST_URL="$STUB" KB_TOKEN="$RIG_TOKEN" install_hooks 2>&1)
  assert_eq "0" "$?" "install.sh exits 0"
  assert_contains "$OUT" "updates:  by hand" "it says so"
  assert_contains "$OUT" "this KB signs no releases" "and why"
  assert_file_missing "$KNOWN" "no key"
  assert_contains "$(ls "$HOOKS")" "update.sh" "update.sh is installed"

  step "the first signed release: one update by hand learns the key"
  stub_release '{"age_days": 9}'
  OUT=$(bash "$HOOKS/update.sh" 2>&1)
  assert_eq "0" "$?" "update.sh exits 0"
  assert_contains "$OUT" "selftest: ok" "the scripts were tried first"
  assert_contains "$OUT" "updates:  by themselves" "from now on they come by themselves"
  assert_eq "$("$RIG_CURL" -sS -H "Authorization: Bearer $RIG_TOKEN" "$STUB/api/setup/signer")" \
    "$(cat "$KNOWN" 2>/dev/null)" "the KB's key is known"
  assert_eq "ok" "$(state result)" "the state says ok"

  step "a week-old release arrives while a session starts, and the session does not wait"
  stub_release '{"age_days": 8, "add": {"kb-mail.sh": "# eight days old"}}'
  local eight="$VERSION" began ended
  stub_release '{"age_days": 6, "add": {"kb-mail.sh": "# six days old"}}'
  echo $(($(date +%s) - 10 * 86400)) >"$HOOKS/.setup-release" # as if set up ten days ago
  look_now
  began=$(date +%s)
  start_session
  ended=$(date +%s)
  assert_le "$((ended - began))" 5 "the start took $((ended - began)) s"
  assert_not_contains "$OUT" "OUT OF DATE" "nobody is told to run a command"
  wait_update
  assert_eq "$eight" "$(installed)" "the release that is a week old is installed"
  assert_file_contains "$HOOKS/kb-mail.sh" "# eight days old" "with its files"
  assert_eq "ok" "$(state result)" "the state says ok"
  assert_eq "" "$(ls -A "$KBSETUP" | grep -E '^(\.|previous)')" "nothing is left lying around"
  assert_file_contains "$KBSETUP/update.log" "are version $eight" "the log is there"

  step "it does not look again within 20 hours"
  local asked
  asked=$(stub_count '.path=="/api/setup/release"')
  start_session resume
  settle
  assert_eq "$asked" "$(stub_count '.path=="/api/setup/release"')" "no further question"

  step "the KB hears how the machine keeps up"
  mk_transcript "$HOME/t.jsonl" 3
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$HOME/t.jsonl" "$WORK" upd)"
  wait_log 'flush story ok bytes='
  assert_eq "ok $eight" "$(stub_field '.path=="/api/ingest-session"' '"\(.hook_update) \(.hook_version)"' | tail -n 1)" \
    "hook_update and hook_version"

  step "a release that somebody else signed is refused, and the next session says it once"
  local before
  before=$(all_hooks)
  stub_release '{"age_days": 7.5, "add": {"kb-mail.sh": "# evil"}, "stranger": true}'
  look_now
  start_session
  wait_update
  assert_eq "refused" "$(state result)" "refused"
  assert_eq "$before" "$(all_hooks)" "no script changed"
  start_session
  assert_contains "$OUT" "[KB setup] Tell your user: REFUSED an update of the KB hook scripts" "it is said"
  start_session
  assert_not_contains "$OUT" "REFUSED" "once"

  step "so is a file that was changed on the way"
  stub_release '{"age_days": 7.4, "add": {"kb-mail.sh": "# good"}, "alter": "turn-start.sh"}'
  look_now
  bash "$HOOKS/update.sh" --auto
  assert_contains "$(state why)" "turn-start.sh is not the file that was signed" "refused"
  assert_eq "$before" "$(all_hooks)" "no script changed"

  step "scripts that do not run here stay out, and are tried twice at most"
  stub_release '{"age_days": 7.3, "add": {"kb-session-brief.sh": "if then"}}'
  look_now
  bash "$HOOKS/update.sh" --auto
  assert_eq "failed " "$(state result) $(state bad)" "once, that may be a full disk"
  assert_contains "$(state why)" "do not work on this machine" "the reason is there"
  look_now
  bash "$HOOKS/update.sh" --auto
  assert_eq "failed $RELEASED" "$(state result) $(state bad)" "twice, and the release is marked"
  assert_eq "$before" "$(all_hooks)" "no script changed"
  asked=$(stub_count ".path | startswith(\"/api/setup/release/$RELEASED\")")
  look_now
  bash "$HOOKS/update.sh" --auto
  assert_eq "$asked" "$(stub_count ".path | startswith(\"/api/setup/release/$RELEASED\")")" "nothing is fetched a third time"

  step "an installation that was cut off is taken back at the next start"
  mkdir "$KBSETUP/previous"
  cp -p "$HOOKS/kb-mail.sh" "$HOOKS/turn-start.sh" "$KBSETUP/previous/"
  printf 'kb-mail.sh\nturn-start.sh\n' >"$KBSETUP/previous/names"
  echo "half a scr" >"$HOOKS/kb-mail.sh"
  start_session
  local i=0
  while [ -d "$KBSETUP/previous" ] && [ "$i" -lt 80 ]; do i=$((i + 1)) && sleep 0.25; done
  wait_update
  assert_eq "$before" "$(all_hooks)" "every script is again as it was"

  step "the next good release repairs everything"
  stub_release '{"age_days": 7.1, "add": {"kb-mail.sh": "# the fix"}}'
  look_now
  start_session
  wait_update
  assert_eq "ok $VERSION" "$(state result) $(installed)" "it is installed"

  step "switched off, it asks nothing, and says when there is something to do"
  printf 'KB_HOOK_AUTO_UPDATE=0\r\n' >>"$CFG" # as an editor on Windows writes it
  look_now
  asked=$(stub_count '.path=="/api/setup/release"')
  start_session
  settle
  assert_contains "$OUT" "Your hook scripts are OUT OF DATE" "the session tells"
  assert_eq "$asked" "$(stub_count '.path=="/api/setup/release"')" "no question"
  local sent
  sent=$(stub_count '.path=="/api/ingest-session"')
  mk_transcript "$HOME/t2.jsonl" 3
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$HOME/t2.jsonl" "$WORK" upd2)"
  i=0
  while [ "$(stub_count '.path=="/api/ingest-session"')" = "$sent" ] && [ "$i" -lt 120 ]; do
    i=$((i + 1)) && sleep 0.25
  done
  assert_eq "off" "$(stub_field '.path=="/api/ingest-session"' '.hook_update' | tail -n 1)" "the KB hears it"
}
