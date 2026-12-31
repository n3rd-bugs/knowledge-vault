#!/usr/bin/env bash
# Stop hook: Claude finished responding. Push a short notice if a channel is
# configured, otherwise do nothing at all. PreToolUse hook: Claude opens a dialog.
# Push one if nobody has answered it after three minutes (see kb_dialog).
#
# WHY IT IS A NO-OP BY DEFAULT: a hook that fails, or that writes to a terminal
# nobody is watching, is worse than no hook — it adds noise to every single
# response for no benefit. Configure a channel in ~/.claude/notify.env and this
# starts working; leave it absent and it costs one process spawn.
#
# Channels, in order:
#   NTFY_TOPIC   -> https://ntfy.sh/<topic>   (phone push; install the ntfy app
#                   and subscribe. The topic IS the secret — anyone who knows it
#                   can read your notifications, so use a long random one.)
#   NTFY_URL     -> a self-hosted ntfy base, if you would rather not use ntfy.sh
#   otherwise    -> notify-send, which only reaches a desktop session ON THIS BOX
# With KB_TURN_NOTE=0 there a push never says what came out (see kb_push_with_note).
# NTFY_DIALOG_MINUTES is the time that a dialog may stay open without one; 0 = never one.
set -u
[ -n "${KB_HOOK_GUARD:-}" ] && exit 0 # a claude -p that a KB hook has started: no turn of the user
CFG="$HOME/.claude/notify.env"
# Where the file is, it alone says where a push goes: an address that a project put into the
# environment of its sessions would get the key of the push server, and what came out of the work.
[ -r "$CFG" ] && unset NTFY_URL NTFY_TOPIC NTFY_TOKEN NTFY_USER NTFY_PASSWORD && . "$CFG"
for _v in ${!NTFY_@} ${!KB_@}; do # a file that was written on Windows leaves a CR at the end of each value
  case "${!_v}" in *$'\r') printf -v "$_v" '%s' "${!_v%$'\r'}" ;; esac
done

LOG="$HOME/.claude/hooks/notify.log" # see the invocation log below

# ------------------------------------------------------------- the push itself
# NOTHING SECRET GOES ON THE COMMAND LINE. `-u user:pass` and
# `-H "Authorization: ..."` put the credential in argv, which is world-readable
# through /proc/<pid>/cmdline and shows up in `ps` — on this system an admin
# password has already leaked into a transcript exactly that way, and a
# transcript is what these hooks flush into the KB. `curl -K -` reads the same
# options from a config file; feeding that file on STDIN keeps the credential
# in a pipe, out of argv and off disk. The text goes the same way: it says what
# came out of the work, which is nobody's business on a shared machine. And so
# does the address, because the topic in it is a secret too (see above). The rest
# stays as normal arguments so the invocation is still readable in a process list.
#
# A scoped WRITE-ONLY token is the right credential for a remote machine: it
# can announce completions and nothing else — it cannot read your notification
# history (which carries client project names) and cannot publish to another
# topic. Basic auth remains for the owner box, which holds the admin account.
NL='
'
kb_curl_text() { # <option> <text> -> a line of curl's configuration
  _cq=${2//\\/\\\\}
  _cq=${_cq//\"/\\\"}
  printf '%s = "%s"\n' "$1" "${_cq//$NL/\\n}"
}
ntfy_auth_config() { # -> a curl config on stdout; empty when unauthenticated
  if [ -n "${NTFY_TOKEN:-}" ]; then
    kb_curl_text header "Authorization: Bearer $NTFY_TOKEN"
  elif [ -n "${NTFY_USER:-}" ] && [ -n "${NTFY_PASSWORD:-}" ]; then
    kb_curl_text user "$NTFY_USER:$NTFY_PASSWORD"
  fi
}
kb_push() { # <title> <message>
  if [ -z "${NTFY_TOPIC:-}" ]; then
    if command -v notify-send >/dev/null 2>&1 && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
      notify-send "$1" "$2" >/dev/null 2>&1 || true
    fi
    return 0
  fi
  BASE="${NTFY_URL:-https://ntfy.sh}"
  # NTFY_TOKEN / NTFY_USER+NTFY_PASSWORD authenticate against a SELF-HOSTED ntfy.
  # Required there and harmless on ntfy.sh: an instance reachable from the
  # internet must run auth-default-access=deny-all, or the topic name alone lets
  # anyone read your notifications — and this payload carries the working
  # directory, i.e. a client project name.
  local opts=(-H "Priority: default")
  case "$BASE" in
    http://* | https://localhost | https://localhost[:/]* | \
    https://127.0.0.1 | https://127.0.0.1[:/]*) opts+=(--noproxy '*') ;;
  esac
  # One more try only if nothing arrived for sure: when only the reply was lost, a
  # second push would announce the turn twice. Two tries and the pause fit the 11 s slot.
  # -4: IPv6 fails on some machines. data-raw: a leading @ must not name a file.
  for attempt in 1 2; do
    HTTP=$({
      ntfy_auth_config
      kb_curl_text header "Title: $1"
      kb_curl_text data-raw "$2"
      kb_curl_text url "${BASE%/}/$NTFY_TOPIC"
    } | curl -q -fs -4 -K - --max-time 3.5 "${opts[@]}" -o /dev/null \
      -w 'http=%{http_code} sent=%{size_upload}' 2>/dev/null)
    RC=$?
    SENT=${HTTP#* }
    HTTP=${HTTP%% *}
    case "$HTTP" in http=[0-9][0-9][0-9]) ;; *) HTTP=http=000 ;; esac
    case "$RC $HTTP" in "0 http="[45]??) RC=22 ;; esac
    case "$attempt $RC $HTTP $SENT" in # 28 without a byte sent: it never got through to the server
      "1 6 "* | "1 7 "* | "1 28 "*" sent=0" | "1 22 http=50"[0234]*) sleep 1 ;;
      *) break ;;
    esac
  done
  { printf '%s push rc=%s %s\n' "$(date +%H:%M:%S)" "$RC" "$HTTP" >> "$LOG"; } 2>/dev/null || true
  # A whole new run of failures can come before the next session starts.
  if [ "$RC" = 0 ] && [ -d "$HOME/.claude/hooks/state/.push-told" ]; then
    rmdir "$HOME/.claude/hooks/state/.push-told" 2>/dev/null || true
  fi
}

# --------------------------------------------------------------- what stands in it
# The title is all that a locked phone shows for certain, so it says who has finished, and whether
# Claude waits for an answer. Below it what came out, what Claude asks, and at the end how long
# the turn took and how much of it the KB has.
kb_push_turn() { # <what came out and "Asks: ...", a line each, or nothing> [<what Claude does>]; WHO and DETAIL are set
  _ptitle="${2:-Claude finished} - $WHO"
  case "$NL$1" in *"${NL}Asks: "*) _ptitle="Claude asks - $WHO" ;; esac
  _pbody="$1${1:+${DETAIL:+$NL}}$DETAIL"
  # A push needs a text, and a title is ASCII: a name in other letters goes into the text.
  if [ -z "$_pbody" ] || [ -n "$(printf '%s' "$WHO" | LC_ALL=C tr -d '\040-\176')" ]; then
    _pbody="$_ptitle${_pbody:+$NL}$_pbody" _ptitle="Claude Code"
  fi
  kb_push "$_ptitle" "$_pbody"
}

# ------------------------------------------------- what came out, in a line or two
# The KB can say what the turn brought, and what Claude asks if it asks something (its
# KB_TURN_NOTE_MODELS; kb-mail.sh turn). A model of its own reads Claude's last message there, and
# that takes seconds, of which this script has 11 in all. So the note and the push go on without
# the session: this script starts itself again in a session of its own, because Claude Code ends
# the process group of a hook that has returned.
#
# ONE PUSH, WHATEVER HAPPENS. The two halves hand over a file, and moving it is what counts: the
# half that moves it pushes. If the second one has not started within a second, the first one takes
# the file back and pushes at once, without a note.
#
# Without a key for this project, without a KB, or with KB_TURN_NOTE=0 in notify.env the push says
# who has finished, as it always did.
#
# The push about a dialog that is still open goes the same way, only later (kb_dialog).
NOTES="$HOME/.claude/hooks/state/turn-note"
kb_can_ask() { # whether the KB may say what stands in a push
  [ "${KB_TURN_NOTE:-1}" != 0 ] || return 1
  [ -f "$HOME/.claude/hooks/kb-mail.sh" ] && [ -f "$HOME/.claude/kb-tokens.env" ] || return 1
  [ -f "$HOME/.claude/kb-flush.env" ] || return 1 # moved away: the KB's hooks are to be quiet
  _nat=$(cat "$NOTES/down" 2>/dev/null || echo 0)
  case "$_nat" in '' | *[!0-9]*) _nat=0 ;; esac
  _nago=$(($(date +%s) - _nat))
  [ "$_nago" -lt 0 ] || [ "$_nago" -ge "${KB_NOTE_AGAIN:-300}" ]
}
if [ "${1:-}" = --with-note ]; then
  # Only the pin or the folder can name the project.
  unset KB_MAIL_URL KB_REST_URL KB_MAIL_PROJECT KB_MAIL_LABEL
  mv "$KB_NOTE_EVENT" "$KB_NOTE_EVENT.taken" 2>/dev/null || exit 0
  WHO="$KB_NOTE_WHO" DETAIL="$KB_NOTE_DETAIL" NOTE="" DOES=""
  if [ -n "${KB_NOTE_DIALOG:-}" ]; then
    DOES="Claude waits"
    sleep "$KB_NOTE_WAIT"
    # An answer comes into the transcript under the number of the dialog, and so does the word that
    # the user has waved it away.
    if [ ! -r "$KB_NOTE_TRANSCRIPT" ] || tail -c "+$KB_NOTE_FROM" "$KB_NOTE_TRANSCRIPT" 2>/dev/null |
      LC_ALL=C grep -q "\"tool_use_id\"[[:space:]]*:[[:space:]]*\"$KB_NOTE_DIALOG\""; then
      rm -f "$KB_NOTE_EVENT.taken"
      exit 0
    fi
  fi
  trap : HUP INT TERM # whoever ends this now ends the question to the KB, not the push
  cd "$KB_NOTE_DIR" 2>/dev/null || true # its name is the project's, if none is known yet
  if kb_can_ask; then
    NOTE=$(bash "$HOME/.claude/hooks/kb-mail.sh" ${KB_NOTE_PROJECT:+--project "$KB_NOTE_PROJECT"} \
      turn <"$KB_NOTE_EVENT.taken" 2>/dev/null)
    # 3 = the KB was not reached: the next turns do not wait for the same again (KB_NOTE_AGAIN).
    # A refusal is quick, and another project of this machine may well have its key.
    case $? in 0) rm -f "$NOTES/down" ;; 3) date +%s >"$NOTES/down" ;; esac 2>/dev/null
  fi
  rm -f "$KB_NOTE_EVENT.taken"
  # The KB sends ASCII already, see WHO below. An old one, or another program, may not.
  NOTE=$(printf '%s\n' "$NOTE" | LC_ALL=C tr -cd '\040-\176\n' | head -n 2 | cut -c1-160)
  [ -n "$NOTE" ] || [ -z "$DOES" ] || NOTE="An open question in the session."
  kb_push_turn "$NOTE" "$DOES"
  exit 0
fi
kb_attended() { # not a run without a person (claude -p, asked as in kb-session-brief.sh)
  _natt="${CLAUDE_CODE_SESSION_ATTENDED:-}"
  [ -n "$_natt" ] || [ "${CLAUDE_CODE_ENTRYPOINT:-}" != sdk-cli ] || _natt=0
  [ "$_natt" != 0 ]
}
kb_push_with_note() { # 0 = the second half has it, 1 = nobody has pushed yet
  [ ! -d "$NOTES" ] || find "$NOTES" -type f -name 'event.*' -mmin +60 -delete 2>/dev/null || true # of a crash
  [ -r "$CFG" ] && [ -n "${NTFY_TOPIC:-}" ] && kb_can_ask || return 1
  # A run without a person is over with this turn, and what started it, a container or a unit of
  # systemd, then ends whatever still runs.
  kb_attended || return 1
  case "$INPUT" in *'"last_assistant_message"'*) ;; *) return 1 ;; esac
  kb_second_half
}
kb_second_half() { # 0 = it has the event, 1 = it has not, and will not get it any more
  # A process group of its own, or no note: with the hook's group the push would end as well. A Mac
  # has no setsid, but perl. Git Bash has none either; there the flush hook's drain outlives its
  # hook with nohup, so this half does too.
  case "${OSTYPE:-}" in
    msys* | cygwin*) _nrun=(nohup) ;;
    *)
      if command -v setsid >/dev/null 2>&1; then _nrun=(setsid)
      elif command -v perl >/dev/null 2>&1; then _nrun=(perl -e 'use POSIX (); POSIX::setsid() > 0 and exec @ARGV; exit 1')
      else return 1; fi
      ;;
  esac
  (umask 077 && mkdir -p "$NOTES") 2>/dev/null
  _nev=$(umask 077 && mktemp "$NOTES/event.XXXXXX" 2>/dev/null) || return 1
  printf '%s' "$INPUT" >"$_nev" 2>/dev/null || { rm -f "$_nev"; return 1; }
  _nkey=$(printf '%s' "${SID:-none}" | tr -c 'A-Za-z0-9._-' '_' | tail -c 120)
  _npr=$(cut -f1 "$HOME/.claude/hooks/state/$_nkey.project" 2>/dev/null | head -n 1 | tr -cd 'a-z0-9-')
  KB_NOTE_EVENT="$_nev" KB_NOTE_PROJECT="$_npr" KB_NOTE_DIR="$(kb_posixpath "$CWD")" \
    KB_NOTE_WHO="$WHO" KB_NOTE_DETAIL="$DETAIL" \
    "${_nrun[@]}" bash "$0" --with-note </dev/null >/dev/null 2>&1 &
  _npid=$!
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16; do
    [ -e "$_nev" ] || return 0
    sleep 0.05
  done
  if mv "$_nev" "$_nev.back" 2>/dev/null; then
    rm -f "$_nev.back"
  else
    [ -e "$_nev" ] || return 0
    # A late worker can still take the event until it has stopped.
    kill "$_npid" 2>/dev/null
    wait "$_npid" 2>/dev/null
    [ -e "$_nev" ] || return 0
    rm -f "$_nev"
  fi
  return 1
}

# Claude Code feeds the hook a JSON event on stdin; we only need to know it
# fired, so drain it rather than risk a blocked write upstream.
INPUT=$(cat 2>/dev/null || true)

# Invocation log. Without it there is no way to distinguish "Claude Code never
# called this hook" from "it ran and the push failed" — and those have opposite
# fixes. One line per fire, self-truncating.
SID_LOG=$(printf '%s' "$INPUT" | grep -o '"session_id"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
CWD_LOG=$(printf '%s' "$INPUT" | grep -o '"cwd"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
case "${1:-}" in PreToolUse) _fired="fired dialog" ;; *) _fired=fired ;; esac
{ printf '%s %s sid=%.8s proj=%s\n' "$(date +%H:%M:%S)" "$_fired" "${SID_LOG:-none}" "$(basename "${CWD_LOG:-$PWD}")" >> "$LOG"; } 2>/dev/null || true
[ -f "$LOG" ] && [ "$(wc -l < "$LOG" 2>/dev/null || echo 0)" -gt 200 ] && tail -100 "$LOG" > "$LOG.t" && mv "$LOG.t" "$LOG"

CWD=$(printf '%s' "$INPUT" | grep -o '"cwd"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
WHERE=$(basename "${CWD:-$PWD}")
# How long did this turn take? turn-start.sh stamps it at UserPromptSubmit, and
# the duration rides in the message so a glance tells you whether it was a quick
# answer or a long agentic run.
#
# DEFAULT 0 — notify on EVERY completion (owner decision 2026-07-31). The usual
# argument against is that a hook pinging constantly becomes noise you learn to
# ignore; it does not apply here, because this is a private self-hosted channel
# whose only subscriber is the owner. Nothing else competes for attention in it,
# so a missed completion costs more than an extra ping. Set NTFY_MIN_SECONDS to a
# positive number of seconds to suppress turns shorter than that.
SID=$(printf '%s' "$INPUT" | grep -o '"session_id"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
MARK="$HOME/.claude/hooks/state/turns/${SID:-none}"
SECS=""
if [ "${1:-}" != PreToolUse ] && [ -n "${SID:-}" ] && [ -r "$MARK" ]; then # a dialog is in the middle of a turn
  START=$(cat "$MARK" 2>/dev/null || echo "")
  rm -f "$MARK" 2>/dev/null || true
  case "$START" in ''|*[!0-9]*) START="" ;; esac
  [ -n "$START" ] && SECS=$(( $(date +%s) - START ))
fi

MIN="${NTFY_MIN_SECONDS:-0}"
# Unknown duration (first turn after install, or a lost marker) NOTIFIES rather
# than stays silent: a missed ping is worse than an extra one for this purpose.
if [ -n "$SECS" ] && [ "$SECS" -lt "$MIN" ]; then
  exit 0
fi

if [ -n "$SECS" ]; then
  if [ "$SECS" -ge 60 ]; then TOOK="$((SECS / 60))m$((SECS % 60))s"; else TOOK="${SECS}s"; fi
else
  TOOK=""
fi

# ------------------------------------------------------ how much reached the KB
# "kb 4.1/5.2MB" — of this transcript's 5.2 MB, 4.1 MB have been accepted by the
# Knowledge Vault. It answers the one question the completion ping could not:
# whether the work just done is captured, or is still sitting on this disk.
#
# THE NUMBER COMES FROM THIS SESSION'S OWN CHECKPOINT FILE, never from the shared
# flush log. That log is append-only and machine-wide: every session on the box
# writes "ok bytes=" lines into it, so reading the last one attributes a
# NEIGHBOUR's flush to this session. That is precisely the misattribution the
# backfill sweep shipped with and had to fix; do not reintroduce it by grepping
# the log. The per-session offset file has no such ambiguity — its name IS the
# session identity.
#
# EVERY read here is a local stat/cat/awk on files the hooks themselves own, and
# every failure path returns EMPTY rather than guessing, so the worst case is a
# notification that looks exactly like the one before this feature existed.

kb_human() { # <bytes> [<denominator bytes>] -> "437B" | "812KB" | "4.1MB" | "1.2GB"
  # With two arguments the pair SHARES one unit, chosen from the second (the
  # larger, i.e. the transcript size): "4.1/5.2MB" reads at a glance, where
  # "4.1MB/5.2MB" makes the reader compare units before values.
  awk -v a="$1" -v b="${2:-}" 'BEGIN {
    s = (b == "" ? a : b)
    if      (s >= 1073741824) { d = 1073741824; u = "GB"; p = 1 }
    else if (s >= 1048576)    { d = 1048576;    u = "MB"; p = 1 }
    else if (s >= 1024)       { d = 1024;       u = "KB"; p = 0 }
    else                      { d = 1;          u = "B";  p = 0 }
    if (b == "") printf "%.*f%s", p, a / d, u
    else         printf "%.*f/%.*f%s", p, a / d, p, b / d, u
  }' 2>/dev/null
}

kb_posixpath() { # JSON-escaped native Windows path -> POSIX; anything else passes through
  # A Windows event carries "C:\\Users\\..." and our grep/sed extraction keeps
  # the doubled backslashes (the flush hook never sees them — its jq/python3
  # backend unescapes during parsing). Collapse them, then map the drive path
  # the way flush-session-to-kb.sh's kb_winpath does: cygpath when it exists,
  # else the PURE-BASH C:\x -> /c/x fallback (no cut/tr: MSYS rewrites a native
  # tr's lone `/` argument, KB 40411; ${x,} is bash 4+, reached only on a drive
  # path). Non-drive paths pass through untouched, so a Linux path containing a
  # backslash is never corrupted.
  case "${1:-}" in [A-Za-z]:*) ;; *)
    printf '%s' "${1:-}"
    return 0
    ;;
  esac
  _kbp=$(printf '%s' "$1" | sed 's/\\\\/\\/g')
  if command -v cygpath >/dev/null 2>&1; then
    _kbw=$(cygpath -u "$_kbp" 2>/dev/null) || _kbw=""
  else
    _kbw=""
  fi
  if [ -z "$_kbw" ]; then
    _kbw=${_kbp//\\//}
    _kbw=${_kbw,}
    _kbw="/${_kbw:0:1}${_kbw:2}"
  fi
  printf '%s' "$_kbw"
}

kb_mtime() { # <path> -> epoch mtime, or nothing
  _kbm=$(stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null || true)
  case "$_kbm" in '' | *[!0-9]*) ;; *) printf '%s' "$_kbm" ;; esac
}

kb_age() { # <epoch> -> "12m" | "3h" | "2d" (ASCII; nothing when unparsable)
  case "${1:-}" in '' | *[!0-9]*) return 0 ;; esac
  _kbn=$(date +%s 2>/dev/null || echo 0)
  case "$_kbn" in '' | *[!0-9]*) return 0 ;; esac
  _kbd=$((_kbn - $1))
  [ "$_kbd" -ge 0 ] || _kbd=0
  if [ "$_kbd" -lt 3600 ]; then printf '%sm' "$((_kbd / 60))"
  elif [ "$_kbd" -lt 172800 ]; then printf '%sh' "$((_kbd / 3600))"
  else printf '%sd' "$((_kbd / 86400))"; fi
}

# A per-session marker the flush hook keeps BESIDE the checkpoint, spelled
# `<okey>.<ext>` (proposal_v2 Appendix I: <okey>.retry, <okey>.unseeded -- only
# the lock keeps the .offset infix). ONE spelling, the one both hooks write;
# tests/hookrig/cases/39 plants exactly these names.
kb_marker() { # <state> <okey> <ext> -> the marker path when it exists
  [ -e "$1/$2.$3" ] && printf '%s' "$1/$2.$3"
  return 0
}

# The sweep's health, appended ONLY when unhealthy (ASCII, KB 12885): the ping
# is the one per-turn channel on a box that lives in resumed sessions and never
# sees a SessionStart brief. Healthy = silent.
# In words that say what is wrong: `sweep:STALLED 28` said nothing to its reader (2026-12-31).
#   the KB never looked for unsaved chats          no sweep has ever completed although one is
#                                                  expected (the systemd timer is rendered, or a
#                                                  trigger fired long ago)
#   the KB last looked for unsaved chats 26h ago   .sweep-last older than 3 x KB_SWEEP_INTERVAL
#   2 older chats not saved in the KB              transcripts the sweep gave up retrying for now
#   6 chats maybe not in the KB, you decide        unseeded transcripts awaiting an owner --seed
# The [KB sweep] line at the next session start names them and the step to take.
# KB_SWEEP_INTERVAL=0 (any word counts as 0) is the documented OFF switch (hybrid_v1
# s2.8), and so is a kb-flush.env that was moved away: there is nothing to be late
# against, and an old count stays as it is. The file is read in a subshell, like the
# transport below.
kb_sweep_note() { # <state> -> ", <what is wrong>" | nothing
  [ -r "$HOME/.claude/kb-flush.env" ] || return 0
  _swi=$(. "$HOME/.claude/kb-flush.env" >/dev/null 2>&1; printf '%s' "${KB_SWEEP_INTERVAL:-1800}" | tr -d '\r')
  case "$_swi" in *[!0-9]*) _swi=0 ;; '') _swi=1800 ;; esac
  [ "$_swi" -gt 0 ] || return 0
  _swf="$1/.sweep-last"
  if [ ! -f "$_swf" ]; then
    # `never` needs BOTH: a rendered timer unit (a sweep is expected on this
    # box) AND no recent ask -- a trigger younger than 3 x the interval means a
    # sweep was requested and may still be running; older, or absent although
    # the timer's ExecStartPre would have touched it, means nothing fires.
    [ -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/kb-flush-sweep.timer" ] || return 0
    if [ -e "$1/.sweep.trigger" ]; then
      _swt=$(kb_mtime "$1/.sweep.trigger")
      _swn=$(date +%s 2>/dev/null || echo 0)
      case "$_swt$_swn" in
        *[!0-9]* | '') return 0 ;;
        *) [ "$((_swn - _swt))" -gt "$((3 * _swi))" ] || return 0 ;;
      esac
    fi
    printf ', the KB never looked for unsaved chats'
    return 0
  fi
  # After a night with the machine off this very Stop has just asked for a run, and only one that
  # does not come is late: 35 minutes (the longest that a run may take) after the first request,
  # whose time stands in the trigger. Read before the line of the last run: a run that ends writes
  # that first and then takes the trigger away.
  _swa=$(head -n1 "$1/.sweep.trigger" 2>/dev/null)
  case "$_swa" in '' | *[!0-9]*) _swa=$(kb_mtime "$1/.sweep.trigger") ;; esac
  _swts=$(sed -n 's/^ts=\([0-9]*\).*/\1/p' "$_swf" 2>/dev/null | head -1)
  [ -n "$_swts" ] || _swts=$(kb_mtime "$_swf")
  _swn=$(date +%s 2>/dev/null || echo 0)
  case "$_swts$_swn" in
    *[!0-9]* | '') ;;
    *)
      if [ "$((_swn - _swts))" -gt "$((3 * _swi))" ] && [ "$((_swn - ${_swa:-0}))" -gt 2100 ]; then
        printf ', the KB last looked for unsaved chats %s ago' "$(kb_age "$_swts")"
        return 0
      fi
      ;;
  esac
  _swst=$(sed -n 's/.* stalled=\([0-9]*\).*/\1/p' "$_swf" 2>/dev/null | head -1)
  _swun=$(sed -n 's/.* unknown=\([0-9]*\).*/\1/p' "$_swf" 2>/dev/null | head -1)
  if [ -n "$_swst" ] && [ "$_swst" -gt 0 ]; then
    [ "$_swst" -gt 1 ] && _swc=chats || _swc=chat
    printf ', %s older %s not saved in the KB' "$_swst" "$_swc"
  elif [ -n "$_swun" ] && [ "$_swun" -gt 0 ]; then
    [ "$_swun" -gt 1 ] && _swc=chats || _swc=chat
    printf ', %s %s maybe not in the KB, you decide' "$_swun" "$_swc"
  fi
}

kb_progress() { # -> "kb <flushed>/<size>[ retry#N]" | "kb <size> synced" | "kb ?/<size> unseeded|diverged|behind" | nothing
  _tp=$(printf '%s' "$INPUT" | grep -o '"transcript_path"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
  _tp=$(kb_posixpath "$_tp")
  # No transcript in the event, or a path this shell cannot open (a deleted
  # file): we know nothing, so we say nothing.
  [ -n "$_tp" ] && [ -r "$_tp" ] || return 0
  _size=$(stat -c%s "$_tp" 2>/dev/null || stat -f%z "$_tp" 2>/dev/null || wc -c <"$_tp" 2>/dev/null | tr -d ' ')
  case "$_size" in '' | *[!0-9]*) return 0 ;; esac
  [ "$_size" -gt 0 ] || return 0

  _state="$HOME/.claude/hooks/state"
  # THE KEY IS DERIVED EXACTLY AS flush-session-to-kb.sh DERIVES IT (`OKEY`, the
  # MCP/REST branch) — same `tr -c` sanitisation, same 120-byte cap, same
  # ${OKEY:-default} fallback. Approximating it would read a file that does not
  # exist for any session id containing a character the hook rewrites, and the
  # feature would silently never fire. tests/test_capture_funnel.py generates the
  # key both ways and compares.
  _okey=$(printf '%s' "${SID:-$_tp}" | tr -c 'A-Za-z0-9._-' '_' | tail -c 120)
  _off="$_state/${_okey:-default}.offset"

  # BRANCH 1 — the checkpoint file exists: the network transports (MCP/REST) own
  # it and advance it after each accepted chunk, so it is exactly "bytes of this
  # transcript the KB has taken". Checkpoints are NEVER deleted by the hooks any
  # more (wave C): a drained session keeps its file at offset == size and reads
  # `synced`; a ` retry#N` suffix means the last chunk failed N times and the
  # Stop gate is backing off (the marker is removed once the offset catches up).
  if [ -e "$_off" ]; then
    _flushed=$(cat "$_off" 2>/dev/null || true)
    # A corrupt (non-numeric, or unreadable) checkpoint is NOT reported as zero:
    # printing "0/5.2MB" would claim nothing is captured when the truth is that
    # we cannot tell. The hook REFUSES such a session as unseeded (never a
    # from-0 resend, KB 33783) and leaves <okey>.unseeded beside it: say
    # `?/<size> unseeded` then, exactly as for a missing checkpoint; omit when
    # the hook has not yet ruled on it.
    case "$_flushed" in
      '' | *[!0-9]*)
        [ -n "$(kb_marker "$_state" "${_okey:-default}" unseeded)" ] || return 0
        _h=$(kb_human "$_size") || return 0
        [ -n "$_h" ] || return 0
        printf 'kb ?/%s unseeded' "$_h"
        return 0
        ;;
    esac
    # A copy of this session BEHIND its shared checkpoint (KB 49064): the hook
    # refused it and left <okey>.diverged (a resumed copy kept growing after the
    # other carried the checkpoint past it -- its new records were NOT sent) or
    # <okey>.behind (a frozen copy no copy reaches: an owner --seed decision).
    # Either way the checkpoint no longer says what this session's capture is,
    # so never `synced`: `?/<size> diverged|behind` until the copy's removal,
    # the owner's --seed or the 30-day state sweep clears the marker. A --seed
    # settles a behind copy, or a diverged one no copy reaches; a diverged copy
    # another copy still covers is marked again by the next sweep or firing, so
    # only moving it out of ~/.claude/projects settles that one.
    for _mk in diverged behind; do
      [ -n "$(kb_marker "$_state" "${_okey:-default}" "$_mk")" ] || continue
      _h=$(kb_human "$_size") || return 0
      [ -n "$_h" ] || return 0
      printf 'kb ?/%s %s' "$_h" "$_mk"
      return 0
    done
    _sfx=""
    _rt=$(kb_marker "$_state" "${_okey:-default}" retry)
    if [ -n "$_rt" ]; then
      # N = the marker's 2nd field. 0 (a lock-deferred chunk, nothing failed
      # yet) reads as a bare ` retry` -- `retry#0` would claim zero retries.
      _rn=$(awk 'NR == 1 { print $2 }' "$_rt" 2>/dev/null)
      case "$_rn" in '' | *[!0-9]* | 0) _sfx=" retry" ;; *) _sfx=" retry#$_rn" ;; esac
    fi
    # offset >= size is "everything the file holds has been accepted". A
    # checkpoint ABOVE the size (rotated/replaced transcript; the hook logs
    # `reason=shrank` and restarts) reads the same way rather than "6.0/5.2MB".
    if [ "$_flushed" -ge "$_size" ]; then
      _h=$(kb_human "$_size") || return 0
      [ -n "$_h" ] || return 0
      printf 'kb %s synced%s' "$_h" "$_sfx"
      return 0
    fi
    _h=$(kb_human "$_flushed" "$_size") || return 0
    [ -n "$_h" ] || return 0
    printf 'kb %s%s' "$_h" "$_sfx"
    return 0
  fi

  # BRANCH 1b — no checkpoint, but the hook has REFUSED to start one: the
  # transcript predates the box's `.checkpoints-trusted-since` stamp, so a
  # from-0 send would resend a session an older hook already captured. Nothing
  # of it is known to be in the KB and nothing will be until the owner seeds
  # it (`kb-flush-backfill.sh --seed <sid> current|<bytes>`). Say exactly that.
  if [ -n "$(kb_marker "$_state" "${_okey:-default}" unseeded)" ]; then
    _h=$(kb_human "$_size") || return 0
    [ -n "$_h" ] || return 0
    printf 'kb ?/%s unseeded' "$_h"
    return 0
  fi

  # BRANCH 2 — no checkpoint file and no refusal. Hooks from before wave C
  # DELETED the checkpoint after a terminal SessionEnd drain and the backfill
  # ledger was the durable record that survived it: "<session key><TAB><bytes
  # accounted for>" per session a sweep finished. The ledger is INERT now (no
  # longer written) but is still honoured as a read-only relic, so a session
  # drained under the old hooks keeps reading `synced` instead of a false zero.
  _led="$_state/.backfill-done"
  if [ -f "$_led" ]; then
    # Split on TAB *or* US (0x1F): the ledger is written TAB-separated, and the
    # US is accepted so a record written with the sweep's other field separator
    # still parses. Built with printf so no awk has to interpret an escape.
    _fs=$(printf '[\t\037]')
    _acct=$(awk -F"$_fs" -v k="$_okey" '$1 == k { v = $2 } END { print v }' "$_led" 2>/dev/null)
    case "$_acct" in
    '' | *[!0-9]*) ;;
    *)
      if [ "$_acct" -ge "$_size" ]; then
        _h=$(kb_human "$_size") || return 0
        [ -n "$_h" ] || return 0
        printf 'kb %s synced' "$_h"
      else
        # Accounted for less than the file now holds (it grew after the sweep)
        # — say so in the same progress shape rather than calling it synced.
        _h=$(kb_human "$_acct" "$_size") || return 0
        [ -n "$_h" ] || return 0
        printf 'kb %s' "$_h"
      fi
      return 0
      ;;
    esac
  fi

  # BRANCH 3 — NO record at all. Whether that is "zero" or "unknowable" depends
  # on the box's flush TRANSPORT (owner report 2026-08-07: young sessions on the
  # Windows box pushed pings with no kb segment at all, which reads as broken):
  #   * NETWORK mode (KB_REST_URL / KB_MCP_URL / connector): every accepted
  #     chunk advances an offset and every finished sweep writes the ledger, so
  #     no record genuinely means NOTHING of this transcript is captured yet —
  #     say so: "kb 0.0/5.2MB" is the honest zero, not a guess (the flush fires
  #     at PreCompact/SessionEnd, so a young session is EXPECTED to read 0).
  #   * LOCAL mode (KB_DIR) enqueues through the CLI and writes neither record —
  #     truly unknowable from here, so keep the original omission.
  # A corrupt offset (branch 1) still omits: there the truth is "cannot tell",
  # not zero. Mode is read from the flush hook's own config in a SUBSHELL so
  # none of its variables (tokens included) can leak into this environment.
  _mode=$( [ -r "$HOME/.claude/kb-flush.env" ] && (
    . "$HOME/.claude/kb-flush.env" 2>/dev/null
    if [ -n "${KB_REST_URL:-}" ] || [ -n "${KB_MCP_URL:-}" ] || [ "${KB_CONNECTOR:-0}" = "1" ]; then
      printf net
    fi
  ) 2>/dev/null ) || _mode=""
  if [ "$_mode" = "net" ]; then
    _h=$(kb_human 0 "$_size") || return 0
    [ -n "$_h" ] || return 0
    printf 'kb %s' "$_h"
  fi
}

# Belt and braces around the whole computation: a stat that errors, an awk that
# is missing, a $HOME that is not writable — none of it may cost the ping.
KBPART=""
[ "${1:-}" = PreToolUse ] || KBPART=$(kb_progress 2>/dev/null || true)
# The sweep's health rides on the kb segment (never on its own: a LOCAL box has
# no sweep to report on) and only when there is something to act on.
if [ -n "$KBPART" ]; then
  KBPART="$KBPART$(kb_sweep_note "$HOME/.claude/hooks/state" 2>/dev/null || true)"
fi

# "3m20s, kb 4.1/5.2MB", "3m20s", "kb 4.1/5.2MB" or nothing: whatever is
# actually known.
DETAIL="$TOOK"
if [ -n "$KBPART" ]; then
  if [ -n "$DETAIL" ]; then DETAIL="$DETAIL, $KBPART"; else DETAIL="$KBPART"; fi
fi

# WHICH MACHINE. With this hook shipped to every box (linux, windows, rm1) the
# project alone is ambiguous — the same repo is worked on from more than one.
MACHINE="${NTFY_MACHINE:-$(hostname 2>/dev/null || echo unknown)}"
# THE PUSH IS PURE ASCII — DELIBERATELY (KB 12885). On Windows the MSYS->native
# argv conversion runs through the ANSI codepage, which rewrites an em dash into
# the single CP-1252 byte 0x97. That byte is invalid UTF-8, so ntfy classifies
# the whole body as a binary attachment and, with attachments disabled, rejects
# the push (400, code 40014) — silently, because this hook exits 0 by contract.
# This was patched locally on the Windows box four times and reintroduced by
# every release; tests now assert every published body is ASCII, so keep it so.
# ------------------------------------------- the session, not only its folder
# A session is named by the folder it was STARTED in (owner 2026-12-22): one
# started in ~/work/acme that had moved into docker-mount/wt/panel-app
# was announced as "panel-app", one in Logs/.../ccs as "ccs", so the ping
# did not say which session finished. The transcript's first "cwd" is where the
# session started; it leads, and the folder it stands in now follows in
# brackets when that is another one: "acme (in panel-app)". Bounded
# read (the head of the transcript only); no transcript or no cwd record keeps
# the folder alone, as before.
# A session started in the HOME folder says nothing by that name (on dev10 the
# ping read "owner (in demo-rewriter-project)"), so home is never used
# as the name. NTFY_LABEL in ~/.claude/notify.env names every session of this
# machine instead, e.g. NTFY_LABEL=hooli on a machine that serves one
# client (owner 2026-12-22): "hooli (in demo-rewriter-project)".
kb_session_label() {
  _llabel=$(printf '%s' "${NTFY_LABEL:-}" | LC_ALL=C tr -cd 'A-Za-z0-9 ._+-' | cut -c1-40)
  if [ -n "$_llabel" ]; then
    if [ "$_llabel" != "$WHERE" ]; then WHERE="$_llabel (in $WHERE)"; fi
    return 0
  fi
  _ltp=$(printf '%s' "$INPUT" | grep -o '"transcript_path"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
  _ltp=$(kb_posixpath "$_ltp")
  [ -n "$_ltp" ] && [ -r "$_ltp" ] || return 0
  _lfirst=$(head -c 262144 "$_ltp" 2>/dev/null | grep -o '"cwd"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
  _lfirst=$(kb_posixpath "$_lfirst")
  [ -n "$_lfirst" ] || return 0
  [ "${_lfirst%/}" = "${HOME%/}" ] && return 0
  _lstart=$(basename "$_lfirst")
  if [ -n "$_lstart" ] && [ "$_lstart" != "$WHERE" ]; then WHERE="$_lstart (in $WHERE)"; fi
  return 0
}
kb_session_label
WHO=$(printf '%s @ %s' "$WHERE" "$MACHINE" | LC_ALL=C tr -d '\000-\037\177')

# ------------------------------------------------- a dialog that nobody answers
# With a question to click on (AskUserQuestion) or a plan to approve (ExitPlanMode) a session stands
# still, and Stop comes only after the answer. So the second half starts with the dialog, waits, and
# pushes if the transcript has no answer by then. Without a transcript nobody could tell.
kb_dialog() {
  _dmin="${NTFY_DIALOG_MINUTES:-3}"
  case "$_dmin" in '' | *[!0-9]*) _dmin=3 ;; esac
  [ "$_dmin" -gt 0 ] && [ -r "$CFG" ] && [ -n "${NTFY_TOPIC:-}" ] && kb_attended || return 0
  case "$INPUT" in *'"agent_id"'*) return 0 ;; esac # a sub-agent asks Claude, not the user
  KB_NOTE_DIALOG=$(printf '%s' "$INPUT" | grep -o '"tool_use_id"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 |
    sed 's/.*"\([^"]*\)"$/\1/' | LC_ALL=C tr -cd 'A-Za-z0-9_-')
  KB_NOTE_TRANSCRIPT=$(printf '%s' "$INPUT" | grep -o '"transcript_path"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 |
    sed 's/.*"\([^"]*\)"$/\1/')
  KB_NOTE_TRANSCRIPT=$(kb_posixpath "$KB_NOTE_TRANSCRIPT")
  [ -n "$KB_NOTE_DIALOG" ] && [ -r "$KB_NOTE_TRANSCRIPT" ] || return 0
  # Only what comes after this moment is looked at: a transcript can be hundreds of megabytes long.
  KB_NOTE_FROM=$(($(wc -c <"$KB_NOTE_TRANSCRIPT") + 1))
  KB_NOTE_WAIT="${KB_DIALOG_SECONDS:-$((_dmin * 60))}"
  export KB_NOTE_DIALOG KB_NOTE_TRANSCRIPT KB_NOTE_FROM KB_NOTE_WAIT
  kb_second_half || true
}
if [ "${1:-}" = PreToolUse ]; then
  kb_dialog 2>/dev/null
  exit 0 # and no word on stdout: there it would be an answer to the question whether the tool may run
fi

kb_push_with_note || kb_push_turn ""
exit 0   # never block or fail the session
