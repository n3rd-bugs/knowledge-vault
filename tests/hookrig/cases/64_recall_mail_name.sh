#!/usr/bin/env bash
# CASE: a prompt also asks whether there is mail, for the name that this session uses.
# PINS: the KB puts one line about unread mail before the notes (src/kbcore/recall.py), so
#       kb-session-brief.sh tells it which mailbox is meant, as kb-mail.sh keeps it in
#       ~/.claude/.kb-mail-names: the last name of this session in this project, `-` for the
#       address without a name. It names none, and so hears nothing about mail, without the
#       project's own token (mail refuses every other), in an unattended run (`claude -p`, which
#       would take the mail of the session that is meant), and with KB_MAIL_NOTE=0. A session
#       start names none either: it gets the whole mail note.
. /rig/lib.sh

new_home recallmail
cfg_rest
install_hooks >/dev/null
BRIEF="$HOOKS/kb-session-brief.sh"
WORK="$HOME/work/mailrepo"
mkdir -p "$WORK"
NAMES="$HOME/.claude/.kb-mail-names"
own_token() { printf 'KB_TOKEN_MAILREPO=%s\n' "$RIG_TOKEN" >"$HOME/.claude/kb-tokens.env"; chmod 600 "$HOME/.claude/kb-tokens.env"; }
named() { # <session> -> the mailbox that a new prompt of that session names
  stub_reset
  fire "$BRIEF" "$(prompt_event "how does the relay gauge $(date +%N) work" "$WORK" | "$RIG_JQ" -c --arg s "$1" '.session_id = $s')"
  stub_field '.path=="/api/recall"' '"[\(.mailbox)]"'
}

step "with the project's own token"
own_token
assert_eq "[-]" "$(named s-1)" "a session without a name, and no file yet"
printf '%s\n' "s-1 mailrepo gate" "s-1 otherrepo other" "s-2 mailrepo build" "s-10 mailrepo ten" >"$NAMES"
assert_eq "[gate]" "$(named s-1)" "the session's own name in this project"
assert_eq "[build]" "$(named s-2)" "another session, another name"
assert_eq "[-]" "$(named s-3)" "a session that never took one"
printf 's-1 mailrepo %s\n' runner >>"$NAMES"
assert_eq "[runner]" "$(named s-1)" "the last one counts"
printf 's-1 mailrepo -\n' >>"$NAMES"
assert_eq "[-]" "$(named s-1)" "or the address without a name"
printf 's-1 mailrepo a"b\\c$(id)\n' >>"$NAMES"
assert_eq "[abcid]" "$(named s-1)" "a damaged line cannot change the request"

step "who names none"
export CLAUDE_CODE_SESSION_ATTENDED=0
assert_eq "[]" "$(named s-2)" "an unattended run"
unset CLAUDE_CODE_SESSION_ATTENDED
export CLAUDE_CODE_ENTRYPOINT=sdk-cli
assert_eq "[]" "$(named s-2)" "an unattended run of an older Claude Code"
unset CLAUDE_CODE_ENTRYPOINT
printf 'KB_MAIL_NOTE=0\n' >>"$CFG"
assert_eq "[]" "$(named s-2)" "KB_MAIL_NOTE=0"
cfg_rest
rm "$HOME/.claude/kb-tokens.env"
assert_eq "[]" "$(named s-2)" "a machine with the shared token only"
own_token
assert_eq "[build]" "$(named s-2)" "control: it is named again"
stub_reset
fire "$BRIEF" "$(start_event startup "$WORK" | "$RIG_JQ" -c '.session_id = "s-2"')"
assert_eq "[]" "$(stub_field '.path=="/api/recall"' '"[\(.mailbox)]"')" "a session start"

finish
