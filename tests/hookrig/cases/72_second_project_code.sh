#!/usr/bin/env bash
# CASE: a one-time code on a machine that is set up already
# PINS: a code used to work on an empty machine only (case 17). On any other, install.sh
#       kept the config, exited 0 and said nothing about the code, so the token of every
#       further project was pasted through a chat. Now:
#         * REST to the same KB: the code is redeemed, that project's KB_TOKEN_<PROJECT>
#           line is added or replaced, and kb-flush.env does not change by one byte;
#         * a code that is not used is never passed over in silence: exit 3, the reason comes
#           last, and the hooks are installed all the same;
#         * LOCAL, CONNECTOR or another KB: the code is not even sent, so it still works
#           once the machine has been changed;
#         * KB_MACHINE replaces the host name, and the KB's warning about a replaced token
#           is passed on;
#         * the token of a person's code never takes the place of the machine's own one that
#           works: session mail takes only that.
. /rig/lib.sh

code() { printf "kbe_"; printf "$1%.0s" $(seq 1 28); }
block() { # <code> [NAME=value...]: the last step of the block that kb_setup prints
  local c="$1"
  shift
  OUT=$(cd "$HOME/.claude/kb-setup" &&
    env KB_ENROL_CODE="$c" KB_REST_URL="$STUB" "$@" bash install.sh 2>"$HOME/err.txt")
  RC=$?
  ERR=$(cat "$HOME/err.txt")
}
new_box() { # <home>
  new_home "$1"
  mkdir -p "$HOME/.claude/kb-setup"
  cp "$SKILL"/*.sh "$HOME/.claude/kb-setup/"
  TOKENS="$HOME/.claude/kb-tokens.env"
}
sent() { stub_count '.path=="/api/enrol"'; }
line_of() { grep "^KB_TOKEN_$1=" "$TOKENS" | cut -d= -f2-; }
PROJECT_TOKEN="kbg_$(printf 'a%.0s' $(seq 1 43))" # what the stub gives for a project
FIRST="kbg_first000000000000000000000000000000000"

step "the first project sets the machine up"
new_box "two projects"
stub_reset
stub_enrol_project first-repo
block "$(code a)"
assert_eq "0" "$RC" "install.sh exits 0"
assert_contains "$OUT" "(REMOTE via $STUB, enrolled with the one-time code)" "the config: line names the mode"
assert_eq "$PROJECT_TOKEN" "$(line_of FIRST_REPO)" "KB_TOKEN_FIRST_REPO is there"
sed -i "s/^KB_TOKEN_FIRST_REPO=.*/KB_TOKEN_FIRST_REPO=$FIRST/" "$TOKENS" # tell the two apart

step "the second project adds one line and changes nothing else"
printf '# my own note\nKB_SWEEP_TIMER=0\n' >>"$CFG"
BEFORE=$(sha256sum <"$CFG")
stub_enrol_project second-repo
block "$(code b)"
assert_eq "0" "$RC" "install.sh exits 0"
assert_eq "$BEFORE" "$(sha256sum <"$CFG")" "kb-flush.env is byte for byte what it was"
assert_eq "$FIRST" "$(line_of FIRST_REPO)" "the first project's token is still there"
assert_eq "$PROJECT_TOKEN" "$(line_of SECOND_REPO)" "the second project's token is there"
assert_eq "600" "$(stat -c %a "$TOKENS")" "kb-tokens.env is 0600"
assert_contains "$OUT" "KB_TOKEN_SECOND_REPO" "the output names the variable"
assert_not_contains "$OUT$ERR" "$PROJECT_TOKEN" "and never the token"
assert_not_contains "$OUT$ERR" "WARNING" "nothing was replaced"

step "the hooks use it, for the folder second_repo"
mkdir -p "$HOME/work/second_repo"
mk_transcript "$HOME/work/second_repo/t.jsonl" 8 second
fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$HOME/work/second_repo/t.jsonl" "$HOME/work/second_repo" s-two)"
i=0
while [ "$i" -lt 100 ] && [ "$(stub_count '.path=="/api/ingest-session"')" = 0 ]; do i=$((i + 1)); sleep 0.2; done
assert_eq "second-repo $PROJECT_TOKEN" "$(stub_field '.path=="/api/ingest-session"' '.project + " " + .bearer' | head -1)" \
  "sent as second-repo with its own token"

step "a code for the same project and machine replaces the line, and the KB's warning is shown"
sed -i 's/^KB_TOKEN_SECOND_REPO=.*/KB_TOKEN_SECOND_REPO=kbg_dead_line/' "$TOKENS"
block "$(code c)"
assert_eq "0" "$RC" "install.sh exits 0"
assert_eq "$PROJECT_TOKEN" "$(line_of SECOND_REPO)" "one line, with the new token"
assert_contains "$ERR" "WARNING: this replaced the live token second-repo@$(hostname)" "whose token it was"

step "a person's code: the machine's own token stays, a dead one is replaced"
PERSON_TOKEN="kbg_$(printf 'b%.0s' $(seq 1 43))"
TBEFORE=$(sha256sum <"$TOKENS")
stub_enrol_project alice:second-repo
block "$(code h)"
assert_eq "3" "$RC" "exit 3"
assert_contains "$(printf '%s\n' "$ERR" | tail -2)" "NOT stored: KB_TOKEN_SECOND_REPO in $TOKENS is this machine's own token" "why, in the last lines"
assert_eq "$TBEFORE" "$(sha256sum <"$TOKENS")" "the tokens are as they were"
sed -i 's/^KB_TOKEN_SECOND_REPO=.*/KB_TOKEN_SECOND_REPO=kbg_dead_line/' "$TOKENS"
block "$(code i)"
assert_eq "0 $PERSON_TOKEN" "$RC $(line_of SECOND_REPO)" "a dead one: replaced"
assert_eq "$BEFORE" "$(sha256sum <"$CFG")" "and it did not become the machine's shared one"
stub_enrol_project second-repo

step "a spent code: exit 3, the reason last, nothing lost"
TBEFORE=$(sha256sum <"$TOKENS")
block "$(code c)"
assert_eq "3" "$RC" "exit 3"
assert_contains "$(printf '%s\n' "$ERR" | tail -2)" "NOT used: the KB refused this code: enrolment code is not valid" "why, in the last lines"
assert_eq "$TBEFORE" "$(sha256sum <"$TOKENS")" "the tokens are as they were"
assert_eq "5" "$(jq -r '[.hooks[][].hooks[]] | length' "$SETTINGS")" "the hooks are registered all the same"

step "the KB cannot be reached: exit 3 and a reason, on a new machine too"
sed -i "s#^KB_REST_URL=.*#KB_REST_URL=http://127.0.0.1:9#" "$CFG"
block "$(code d)" KB_REST_URL=http://127.0.0.1:9
assert_eq "3" "$RC" "exit 3"
assert_contains "$ERR" "NO RESPONSE from http://127.0.0.1:9" "on the machine that is set up"
new_box "no network"
block "$(code d)" KB_REST_URL=http://127.0.0.1:9
assert_eq "3" "$RC" "exit 3"
assert_contains "$ERR" "NO RESPONSE from http://127.0.0.1:9" "on a new one (it ended without a word)"
assert_file_missing "$CFG" "which does not look set up"

step "a machine that cannot use the token does not spend the code"
SERVER_V=$("$RIG_CURL" -fsS -H "Authorization: Bearer $RIG_TOKEN" "$STUB/api/setup/manifest.json" | jq -r .version)
for mode in LOCAL CONNECTOR another-KB; do
  new_box "mode $mode"
  case "$mode" in
    LOCAL) cfg_local "$HOME/data-server" /usr/bin/uv && why="LOCAL mode" ;;
    CONNECTOR) cfg_connector && why="claude.ai connector" ;;
    *) cfg_rest "$RIG_TOKEN" https://kb.example.org && why="sends to https://kb.example.org" ;;
  esac
  stub_reset
  stub_enrol_project third
  block "$(code e)"
  assert_eq "3" "$RC" "$mode: exit 3"
  assert_contains "$ERR" "$why" "$mode: the reason"
  assert_eq "0" "$(sent)" "$mode: the code was not sent"
  assert_eq "$SERVER_V" "$(cat "$HOOKS/.setup-version" 2>/dev/null)" "$mode: the hooks are checked and stamped all the same"
done
mv "$CFG" "$CFG.away" # what the message says to do
block "$(code e)"
assert_eq "0|1" "$RC|$(sent)" "with that file moved away the same code works"

step "KB_MACHINE is the machine's name, and is kept for its next code"
new_box "named"
stub_reset
stub_enrol_project one
block "$(code f)" KB_MACHINE=pc-wsl
stub_enrol_project two
block "$(code g)"
assert_eq "pc-wsl pc-wsl" "$(stub_field '.path=="/api/enrol"' '.machine' | tr '\n' ' ' | sed 's/ $//')" "both codes were redeemed as pc-wsl"

finish
