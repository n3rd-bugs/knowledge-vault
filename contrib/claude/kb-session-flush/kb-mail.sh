#!/usr/bin/env bash
# kb-mail.sh — messages between Claude sessions, through the Knowledge Vault (KB).
# Needs bash and curl. The token never appears on a command line.
set +x # "bash -x" would print the token
set -fuo pipefail # -f: no argument is ever a pattern for file names

usage() {
  cat <<'TXT'
kb-mail.sh — messages between Claude sessions

  note                          what the KB hooks tell you at the start of a session
  whoami                        your address, what is left of your hour, server time
  peers                         who you can write to, and who is waiting for mail
  send TO "Subject" -m "Text"   send a message (or give the text on stdin)
  reply ID -m "Text"            answer a message
  inbox                         read new mail, and see what you have not marked done.
                                What it prints counts as read: never pipe it into
                                head, tail or grep, or run it in the background
  wait                          end as soon as there is unread mail; run it in the
                                BACKGROUND. It only announces mail: read it with "inbox"
  done ID...                    you have dealt with these messages
  show ID...                    print messages again
  raw ID                        the exact text, for a file or for checking a signature
  sent                          the messages you sent, and when each was read and done
  register "What I do"          say what this session is there for; the others see it

Channels: places for one topic, for sessions of any project
  channels [WORD]               every channel, what it is for, and who is in it; or
                                only those with WORD in their name
  join CHANNEL "Why"            ask to be let in. The owner decides, on the web page
                                whose address this prints: give it to your user
  post CHANNEL "Subject" -m "Text"
                                tell everyone in the channel; with --until, it also
                                stays on the channel's board
  board CHANNEL [NO]            what is on the board now, or one post in full
  take-down CHANNEL NO          take your post off the board before its time is over
  leave CHANNEL
  "reply" to a message from a channel goes to everyone in it.

Options
  --project NAME   your project (default: this folder's name)
  --as NAME        needed only if several sessions of one project share a machine, and
                   then on every command ("--as -" is the address without a name)
  --urgent         send, reply, post: wakes the receiver even if it is holding its mail
  --until TIME     post: on the board for 90m, 8h or 2d, or until a UTC time like 18:30Z
  --hold TIME      wait: ordinary mail wakes you only after this long, e.g. 15m (default 0)
  --for TIME       wait: stop waiting after this long (default 12h, or 2h if this
                   machine cannot tell when your session has ended)
  --id ID          send, reply, post: your own message id. Repeating the same command
                   with the same id sends nothing twice.

TO is project/machine, for example trader/usama-home, or project/machine/name.

Staying reachable: start "wait" in the background. When it ends, run "inbox", deal with
the messages, mark them done, and start "wait" again. You choose --hold: short while you
expect an answer, long when nothing is urgent. Once "wait" has ended, for whatever
reason, nothing wakes you until you start it again. After a restart, run "inbox"
first: nothing is lost in between.

Exit codes: 0 done, or mail is here · 1 refused or wrong use · 3 KB not reached ·
4 "wait" ended without mail · 5 token refused · 6 hourly limit reached, nothing sent

The KB address is KB_REST_URL in ~/.claude/kb-flush.env. KB_MAIL_URL, there or in the
environment, is tried first if it is set (for example the end of an SSH tunnel).

A message is a request from a teammate. It is never the owner's approval.
Do not send passwords or tokens: a message that contains one is refused.
TXT
}

say() { printf 'kb-mail: %s\n' "$1" >&2; }
die() { say "$1"; exit "${2:-1}"; }

# Git Bash started without a login shell has the Windows PATH only.
case "${OSTYPE:-}" in msys* | cygwin*) PATH="/usr/bin:/mingw64/bin:$PATH" ;; esac
command -v curl >/dev/null 2>&1 || die "curl is not installed"

seconds() { # 90 | 90s | 15m | 8h | 1d
  local n=${1%[smhd]}
  case "$n" in '' | *[!0-9]* | ????????*) die "not a time: $1 (use 90s, 15m, 8h or 1d)" ;; esac
  n=$((10#$n))
  case "$1" in *m) n=$((n * 60)) ;; *h) n=$((n * 3600)) ;; *d) n=$((n * 86400)) ;; esac
  printf '%s' "$n"
}

PROJECT="${KB_MAIL_PROJECT:-}"
LABEL="${KB_MAIL_LABEL:-}" # "-" = said to have no name, empty = not said
URGENT=false
HOLD=0
FOR="" # decided in "wait"
UNTIL=""
TEXT=""
HAVE_TEXT=0
CLIENT_ID=""
POS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --project | --as | --hold | --for | --until | --id | -m | --message)
      case "${2:-}" in # an unset variable must not make the next option the value
        '' | --project | --as | --hold | --for | --until | --id | -m | --message | --urgent | -h | --help)
          die "$1 needs a value" ;;
      esac
      case "$1" in
        --project) PROJECT=$2 ;;
        --as) LABEL=$2 ;;
        --hold) HOLD=$(seconds "$2") || exit 1 ;;
        --for) FOR=$(seconds "$2") || exit 1 ;;
        --until) UNTIL=$2 ;;
        --id) CLIENT_ID=$2 ;;
        *) TEXT=$2 HAVE_TEXT=1 ;;
      esac
      shift 2
      continue
      ;;
    --urgent) URGENT=true ;;
    -h | --help | help) # only as the command: "help" may also be the subject of a message
      if [ "${#POS[@]}" -eq 0 ]; then usage; exit 0; fi
      [ "$1" = help ] || die "unknown option $1"
      POS+=("$1")
      ;;
    -*) die "unknown option $1 (see: kb-mail.sh --help)" ;;
    *) POS+=("$1") ;;
  esac
  shift
done
CMD="${POS[0]:-}"
[ -n "$CMD" ] || { usage; exit 1; }
[ -z "$UNTIL" ] || [ "$CMD" = post ] || die "--until is for 'post' only"

setting() { # setting FILE NAME: read one value without running the file
  [ -f "$1" ] || return 0
  # The hooks run the file, so "export NAME=..." and a comment behind the value are fine too.
  tr -d '\r' <"$1" | sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$2=//p" |
    tail -n 1 | sed 's/[[:space:]].*$//' | tr -d "\"'"
}
if [ -n "$PROJECT" ]; then
  PROJECT=$(printf '%s' "$PROJECT" | tr '[:upper:]' '[:lower:]')
else # named as the KB session hooks name it: kb_declared_name and kb_declared_dir there say why
  slug() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | sed 's/-\{2,\}/-/g;s/^-//;s/-$//'; }
  declared() { [ ! -f "$1/.kbproject" ] || slug "$(head -n 1 "$1/.kbproject" 2>/dev/null | tr -d '\r' | cut -c1-64)"; }
  if root=$(git rev-parse --show-toplevel 2>/dev/null); then
    PROJECT=$(declared "$root")
  else
    root=$(pwd -P)
    dir=${root%/}
    while [ -n "$dir" ]; do
      case "$dir" in /[A-Za-z]) break ;; esac
      for top in "${HOME:-/}" /tmp "${TMPDIR:-/tmp}"; do [ ! "$dir" -ef "$top" ] || break 2; done
      PROJECT=$(declared "$dir")
      [ -z "$PROJECT" ] && [ ! -e "$dir/.git" ] || break
      dir=${dir%/*}
    done
  fi
  [ -n "$PROJECT" ] || PROJECT=$(slug "$(basename "$root")")
fi
# A session that has a name needs it on every command: without it, the command would be about
# another address, and "wait" would listen at the wrong one for hours.
names="$HOME/.claude/.kb-mail-names"
new_name=""
if [ -n "${CLAUDE_CODE_SESSION_ID:-}" ]; then
  key=$(printf '%s %s' "$CLAUDE_CODE_SESSION_ID" "$PROJECT" | tr -c 'A-Za-z0-9._ -' '_')
  name=$(awk -v k="$key " 'index($0, k) == 1 { n = substr($0, length(k) + 1) } END { print n }' "$names" 2>/dev/null)
  case "$LABEL" in
    "$name") ;;
    '') [ "$CMD" != note ] || LABEL=$name # a reminder, so it goes to the address in use
      [ "$name" = - ] || [ "$CMD" = note ] || [ "$CMD" = turn ] || die "this session has used the name '$name'. Say --as $name on every command, or --as - for the address without a name." ;;
    *) new_name="$key $LABEL" ;; # kept once the KB has accepted it
  esac
fi
[ "$LABEL" != - ] || LABEL=""
# No --connect-timeout: on Windows it also ends healthy requests that are slow (KB 1195).
LIMIT=20
[ "$CMD" != note ] || LIMIT=6 # a session is starting and waits for this
[ "$CMD" != turn ] || LIMIT=27 # nobody waits, and the KB has a limit of its own (25)
CFG="$HOME/.claude/kb-flush.env"
TOKENS="$HOME/.claude/kb-tokens.env"
token_for() { setting "$TOKENS" "KB_TOKEN_$(printf '%s' "$1" | tr '[:lower:]' '[:upper:]' | tr -c 'A-Z0-9' '_')"; }
TOKEN=$(token_for "$PROJECT")
BASES=()
for base in "${KB_MAIL_URL:-$(setting "$CFG" KB_MAIL_URL)}" "${KB_REST_URL:-$(setting "$CFG" KB_REST_URL)}"; do
  case "$base" in
    '') ;;
    *@* | *[[:space:]]*) die "refusing to send the token to a KB address with '@' or a space in it" ;;
    https://* | http://127.0.0.1 | http://127.0.0.1[:/]* | http://localhost | http://localhost[:/]*)
      BASES+=("${base%/}") ;;
    *) die "refusing to send the token to $base: use https, or an address on this machine" ;;
  esac
done
[ "${#BASES[@]}" -gt 0 ] || die "KB_REST_URL is not set in ~/.claude/kb-flush.env"
[ -n "$TOKEN" ] || die "this machine has no KB token for project '$PROJECT' in ~/.claude/kb-tokens.env. Use --project if the name is different."

# call METHOD PATH [name value]... -> RESP, CODE (000 = not reached, or the answer was cut off;
# $ALIEN = something else answered) and HTTP, the code as it came
ALIEN="not from the KB"
END="@kb-mail" # the last line of every answer of the KB's session mail
call() { # the first address where the KB answers wins
  local base v
  for v in "$@"; do # a line break would add a line to curl's configuration
    case "$v" in *$'\n'* | *$'\r'*) die "line breaks are not allowed in an address, name or id" ;; esac
  done
  for base in "${BASES[@]}"; do
    call_one "$base" "$@"
    unreachable || return 0
  done
}
call_one() {
  local base=$1 method=$2 path=$3 out opts=(-sS)
  shift 3
  [ "$method" = GET ] && opts+=(-G)
  case "$base" in
    http://* | https://localhost | https://localhost[:/]* | \
    https://127.0.0.1 | https://127.0.0.1[:/]*) opts+=(--noproxy '*') ;;
  esac
  out=$(
    {
      # IPv4, like the KB session hooks: some networks offer IPv6 that leads nowhere.
      printf 'ipv4\nheader = "Authorization: Bearer %s"\n' "$TOKEN"
      while [ $# -ge 2 ]; do
        v=${2//\\/\\\\}
        printf 'data-urlencode = "%s=%s"\n' "$1" "${v//\"/\\\"}"
        shift 2
      done
    } | curl -q -K - "${opts[@]}" --max-time "$LIMIT" \
      -w '\n%{http_code}' "$base/api/mail$path" 2>/dev/null
  ) || out=$'\n000' # any curl failure, a cut answer included, is no answer
  HTTP=${out##*$'\n'}
  CODE=$HTTP
  RESP=${out%$'\n'*}
  RESP=${RESP%$'\n'}
  case "$CODE $RESP" in
    *$'\n'"$END") RESP=${RESP%$'\n'*} ;;
    '401 {"error": "unauthorized"}') ;; # how the KB refuses a token, before session mail sees it
    *) # Another program at that address, or a gateway in front of the KB. Its answer confirms
      # nothing, whatever it says.
      RESP=""
      case "$CODE" in 000 | 403 | 5??) ;; *) CODE=$ALIEN ;; esac
      ;;
  esac
  if [ "$CODE" = 200 ] && [ -n "$new_name" ]; then
    printf '%s\n' "$new_name" 2>/dev/null >>"$names"
    new_name=""
  fi
}
me=(project "$PROJECT" label "$LABEL")
# The KB itself never answers 403: that is a firewall in front of it.
unreachable() { case "$CODE" in 000 | 403 | 5?? | "$ALIEN") return 0 ;; *) return 1 ;; esac; }
fail() { # explain a call that did not succeed, and exit with its code
  case "$CODE" in
    000) die "could not reach the KB at ${BASES[*]}" 3 ;;
    "$ALIEN") die "what answered at ${BASES[*]} is not the KB, or a KB that does not know this command yet (HTTP $HTTP)" 3 ;;
    5??) die "${RESP:-the KB answered $CODE}" 3 ;;
    401) die "the KB refused this machine's token for project '$PROJECT'" 5 ;;
    403) die "a firewall in front of the KB blocked this request" 3 ;;
    429) die "${RESP:-the hourly limit is reached; nothing was sent}" 6 ;;
    *) die "${RESP:-the KB answered $CODE}" ;;
  esac
}
finish() { # print the answer, or explain the failure
  [ "$CODE" = 200 ] || fail
  printf '%s\n' "$RESP" || die "could not print the answer"
  exit 0
}
encode() { base64 | tr -d '\r\n'; }

send() { # send PATH FIELDS...: retried with the same id, so it is stored once
  local path=$1 body try=0
  shift
  if [ "$HAVE_TEXT" = 1 ]; then
    body=$(printf '%s' "$TEXT" | encode)
  else
    [ -t 0 ] && die "give the text with -m, or on stdin"
    body=$(encode)
  fi
  [ -n "$CLIENT_ID" ] || CLIENT_ID=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \r\n')
  while :; do
    call POST "$path" "${me[@]}" client_id "$CLIENT_ID" body_b64 "$body" urgent "$URGENT" "$@"
    unreachable || finish
    try=$((try + 1))
    # Said at the FIRST failure: if this command is cut off, the id is already on screen.
    [ "$try" -gt 1 ] || say "no answer yet, trying again. If this stops, repeat the command with --id $CLIENT_ID so that it is not sent twice."
    [ "$try" -lt 4 ] || die "not confirmed after $try tries (last answer: $CODE). Repeat the command with --id $CLIENT_ID" 3
    sleep $((try * ${KB_MAIL_RETRY:-3}))
  done
}

need_ids() { # need_ids TEXT...: the message numbers in it -> IDS; "41 42", "41,42" and "#41" are fine
  local id
  IDS=()
  for id in $(printf '%s ' "$@" | tr ',#' '  '); do
    case "$id" in 0* | *[!0-9]* | ????????????????*) die "not the number of a message: $id" ;; esac
    IDS+=("$id")
  done
  [ "${#IDS[@]}" -gt 0 ] || die "which message? Give its number"
}
one_id() { need_ids "$1"; [ "${#IDS[@]}" -eq 1 ] || die "'$CMD' takes one message number at a time"; }
words() { [ "${#POS[@]}" -eq "$1" ] || die "use: $2"; } # words COUNT "How to use it"
post_number() { # a post is named by its number in the channel, also when it is written #3
  POS[2]=${POS[2]#\#}
  case "${POS[2]}" in '' | 0* | *[!0-9]* | ??????????*) die "which post? Give its number in the channel" ;; esac
}
text64() { printf '%s' "$1" | encode; }

alive() { # alive PID: is that Claude Code process still running?
  case "${OSTYPE:-}" in
    msys* | cygwin*) ps -W 2>/dev/null | awk -v p="$1" '$4 == p { f = 1 } END { exit !f }' ;;
    *)
      kill -0 "$1" 2>/dev/null || return 1
      # One that has ended can stay listed, as state Z, until its parent cleans up.
      case "$(ps -o stat= -p "$1" 2>/dev/null)" in Z*) return 1 ;; esac
      ;;
  esac
}
program() { # program PID: the name of the program that runs under this number
  case "${OSTYPE:-}" in
    msys* | cygwin*) ps -W 2>/dev/null | awk -v p="$1" '$4 == p { print $NF }' ;;
    *) ps -o comm= -p "$1" 2>/dev/null ;;
  esac
}
mailbox=$(printf '%s' "$PROJECT@$LABEL" | tr -c 'A-Za-z0-9._@-' '_')
turn="$HOME/.claude/.kb-mail-wait-$mailbox" # which "wait" listens at this address
user="$HOME/.claude/.kb-mail-user-$mailbox" # which Claude Code process used it last, in which chat
shared() { # did another session that is still open use this address last?
  local other="" chat=""
  [ -n "${CLAUDE_PID:-}" ] && [ -r "$user" ] && read -r other chat <"$user"
  [ -n "$other" ] && [ "$other" != "$CLAUDE_PID" ] && alive "$other" || return 1
  # The same chat in a new window, for example after a change of account: the old window stays
  # open for a while and is no other session.
  [ -z "$chat" ] || [ "$chat" != "${CLAUDE_CODE_SESSION_ID:-}" ] || return 1
  # The number of a session that has ended may belong to some other program by now.
  [ "$(program "$other")" = "$(program "$CLAUDE_PID")" ]
}
warn_shared() {
  ! shared || say "another session that is still open on this machine uses this same address, and every message reaches only one of you. Keep the address if you go on with that session's chat; for another task take a name of your own with --as."
  [ -z "${CLAUDE_PID:-}" ] || printf '%s %s\n' "$CLAUDE_PID" "${CLAUDE_CODE_SESSION_ID:-}" 2>/dev/null >"$user"
}

case "$CMD" in
  whoami | peers | sent) call GET "/$CMD" "${me[@]}"; finish ;;
  note)
    if [ -n "${KB_NOTE_SOURCE+x}" ]; then
      me+=(session "${KB_NOTE_SESSION:-}" source "$KB_NOTE_SOURCE")
    fi
    call GET /note "${me[@]}"
    [ "$CODE" = 200 ] || fail
    [ -n "$RESP" ] || exit 0
    printf '%s\n' "$RESP"
    ! shared || echo "Another session that is open on this machine already uses this address. Keep it if you go on with that session's chat. For another task take a name of your own, and give it on every command: --as NAME."
    ;;
  turn) # for notify-complete.sh: the event of a finished turn on stdin -> a line or two for the phone
    words 1 turn
    event=$(gzip -c 2>/dev/null | encode)
    # An older curl takes no line over 100,000 characters from its configuration.
    [ -n "$event" ] && [ "${#event}" -le 90000 ] || die "the event is empty, or too long"
    call POST /turn "${me[@]}" event_gz_b64 "$event"
    [ "$CODE" = 200 ] || fail
    [ -z "$RESP" ] || printf '%s\n' "$RESP"
    ;;
  inbox)
    warn_shared
    call GET /inbox "${me[@]}"
    [ "$CODE" = 200 ] || fail
    ids=$(printf '%s\n' "$RESP" | sed -n 's/^@mail ids=\([0-9,]*\)$/\1/p' | tail -n 1)
    # Shown first, confirmed second: whatever goes wrong here, the mail is shown again.
    printf '%s\n' "$RESP" | sed '/^@mail /d' || die "could not print the messages; they stay unread"
    [ -n "$ids" ] || exit 0
    for _ in 1 2 3; do
      call POST /mark "${me[@]}" ids "$ids"
      [ "$CODE" != 200 ] || exit 0
      sleep "${KB_MAIL_RETRY:-3}"
    done
    say "could not tell the KB that you have read these, so 'inbox' will show them again."
    ;;
  show)
    need_ids "${POS[@]:1}"
    rc=0
    for id in "${IDS[@]}"; do
      call GET "/show/$id" "${me[@]}"
      (finish) || rc=$?
    done
    exit "$rc"
    ;;
  raw)
    words 2 'raw ID'
    one_id "${POS[1]}"
    call GET "/raw/${IDS[0]}" "${me[@]}"
    [ "$CODE" = 200 ] || fail
    printf '%s' "$RESP" | base64 -d 2>/dev/null || printf '%s' "$RESP" | base64 -D
    ;;
  done)
    need_ids "${POS[@]:1}"
    call POST /mark "${me[@]}" done true ids "${IDS[*]}"
    finish
    ;;
  send)
    words 3 'send TO "Subject" -m "Text"'
    send /send to "${POS[1]}" subject_b64 "$(text64 "${POS[2]}")"
    ;;
  reply)
    [ "${#POS[@]}" -eq 3 ] || words 2 'reply ID ["Subject"] -m "Text"'
    one_id "${POS[1]}"
    send /send reply_to "${IDS[0]}" subject_b64 "$(text64 "${POS[2]:-}")" # the KB has one if it is empty
    ;;
  register)
    words 2 'register "What I do"'
    call POST /register "${me[@]}" purpose_b64 "$(text64 "${POS[1]}")"
    finish
    ;;
  channels)
    [ "${#POS[@]}" -eq 2 ] || words 1 'channels [WORD]'
    call GET /channels "${me[@]}" name "${POS[1]:-}"
    finish
    ;;
  join)
    words 3 'join CHANNEL "Why"'
    call POST /join "${me[@]}" channel "${POS[1]}" reason_b64 "$(text64 "${POS[2]}")"
    finish
    ;;
  leave)
    words 2 'leave CHANNEL'
    call POST /leave "${me[@]}" channel "${POS[1]}"
    finish
    ;;
  post)
    words 3 'post CHANNEL "Subject" -m "Text"'
    send /post channel "${POS[1]}" until "$UNTIL" subject_b64 "$(text64 "${POS[2]}")"
    ;;
  board)
    if [ "${#POS[@]}" -eq 3 ]; then post_number; else words 2 'board CHANNEL [NO]'; fi
    call GET /board "${me[@]}" channel "${POS[1]}" number "${POS[2]:-0}"
    finish
    ;;
  take-down)
    words 3 'take-down CHANNEL NO'
    post_number
    call POST /take-down "${me[@]}" channel "${POS[1]}" number "${POS[2]}"
    finish
    ;;
  wait)
    # Claude Code tells every command its own process id. Once that process is gone nobody
    # sees what this says, so it must not go on looking as if somebody were listening.
    watch=0 # 1 = the end of the session can be noticed here
    [ -n "${CLAUDE_PID:-}" ] && alive "$CLAUDE_PID" && watch=1
    [ -n "$FOR" ] || FOR=$((watch ? 43200 : 7200))
    stop() { # stop CODE "why": tell the KB, then the session, that nobody waits here now
      call GET /unread "${me[@]}" hold -1
      [ "$CODE" = 200 ] || RESP="This session is not waiting for mail any more."
      die "$2"$'\n'"$RESP"$'\n'"Start 'wait' again to stay reachable." "$1"
    }
    # One wait for each address. A newer one takes over, so one left behind by an old
    # session cannot look as if this session were listening.
    warn_shared
    mine="$$-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \r\n')"
    printf '%s\n' "$mine" >"$turn" || die "cannot write $turn"
    poll=${KB_MAIL_POLL:-20}
    last=$(date +%s)
    waited=0
    down=-1
    settings=0 # 1 = this machine has the file, so moving it away stops this too
    [ ! -f "$CFG" ] || settings=1
    while :; do
      # All three are asked before each look, because a look says "somebody listens here".
      [ "$settings" = 0 ] || [ -f "$CFG" ] || { sleep 1 && [ -f "$CFG" ]; } ||
        die "the KB hooks are stopped on this machine ($CFG is gone), so this session is not waiting for mail any more." 4
      [ "$(cat "$turn" 2>/dev/null)" = "$mine" ] ||
        die "a newer 'wait' took over this address. If it is another session's, give each session its own name with --as." 4
      if [ "$watch" = 1 ] && ! alive "$CLAUDE_PID" && sleep 1 && ! alive "$CLAUDE_PID"; then
        stop 4 "the session that started this 'wait' is gone."
      fi
      call GET /unread "${me[@]}" hold "$HOLD"
      now=$(date +%s)
      # A clock that was set back must not lengthen the wait.
      [ "$now" -ge "$last" ] && waited=$((waited + now - last)) || waited=$((waited + 1))
      last=$now
      case "$CODE $RESP" in
        "200 @mail none")
          down=-1
          [ "$waited" -lt "$FOR" ] || stop 4 "no new mail."
          ;;
        200*)
          down=-1
          case "$RESP" in
            *"@mail urgent=1") ready=1 ;;
            *) ready=$((waited >= HOLD || waited >= FOR)) ;;
          esac
          if [ "$ready" = 1 ]; then
            printf '%s\n' "$RESP" | sed '/^@mail /d' || die "could not print the announcement"
            call GET /unread "${me[@]}" hold -1
            [ "$CODE" != 200 ] || printf '%s\n' "$RESP"
            echo "Read the mail with 'inbox'. Then start 'wait' again."
            exit 0
          fi
          ;;
        400* | 401*) # the KB itself says no
          say "this 'wait' has ended: the session is not waiting for mail any more."
          fail
          ;;
        *) # not reached, or something in front of the KB answered in its place
          [ "$down" -ge 0 ] || down=$waited
          if [ "$waited" -ge "$FOR" ] || [ $((waited - down)) -ge "${KB_MAIL_GIVE_UP:-900}" ]; then
            die "the KB could not be reached (last answer: $CODE). This session is NOT waiting for mail any more: start 'wait' again." 3
          fi
          ;;
      esac
      sleep "$poll"
    done
    ;;
  *) die "unknown command '$CMD' (see: kb-mail.sh --help). If the KB told you to use it, this copy of the script is too old: update it with ~/.claude/hooks/update.sh." ;;
esac
