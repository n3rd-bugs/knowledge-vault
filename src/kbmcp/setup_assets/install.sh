#!/usr/bin/env bash
# Install the KB session-flush hook on THIS machine: writes the hook script,
# creates ~/.claude/kb-flush.env (LOCAL if a KB repo is here, else a REMOTE stub),
# and registers ONE dispatcher hook per event (PreCompact, SessionEnd,
# SessionStart, UserPromptSubmit, PreToolUse for the two tools that open a dialog,
# Stop) in ~/.claude/settings.json. Idempotent.
#
# NO SUDO REQUIRED. jq is preferred but optional: the installer and the hooks
# fall back to python3, and jq can be a static binary you drop in ~/.local/bin,
# next to the hooks, or point KB_JQ at. Only when NEITHER exists do we stop, and
# then loudly, with those instructions (never "apt install jq" -- a locked-down
# box has no root, so that was a dead end).
set -euo pipefail

# >>> KB PORTABLE BLOCK v1 — BYTE-IDENTICAL in install.sh, flush-session-to-kb.sh,
# kb-session-brief.sh, kb-mcp-call.sh and kb-flush-backfill.sh. tests/hookrig/
# cases/26 extracts it from all five and diffs, so never hand-edit one copy. It exists because a locked-down
# box (no sudo, no jq) used to be a dead end: install.sh aborted with "apt install
# jq" and both hooks exited 0 in SILENCE, capturing nothing forever.
# Provides: platform detection, native-path conversion, a TRUSTWORTHY timeout, a
# detach command, and a JSON backend chain -- jq on PATH, a jq co-located with the
# hooks, $KB_JQ, then python3 -- plus the loud, sudo-free failure when none exist.

# Git Bash/MSYS/Cygwin spawned as a NON-login shell (Claude Code running a raw
# usr\bin\bash.exe) inherits the WINDOWS PATH: no /usr/bin, no /mingw64/bin, a
# native GnuWin32 tr first -- so uname, cut, tr, awk and grep miss or misbehave
# (KB 40411). Put the MSYS dirs back first. $OSTYPE is bash's own, so this needs
# no external binary; on Linux/macOS it is a no-op.
case "${OSTYPE:-}" in msys* | cygwin*)
  for _kbpd in /usr/bin /mingw64/bin; do [ -d "$_kbpd" ] && PATH="$_kbpd:$PATH"; done
  export PATH
  ;;
esac
KB_UNAME=$(uname -s 2>/dev/null || echo unknown)
# $OSTYPE first: uname is itself a /usr/bin binary, so under that PATH it was
# missing and KB_UNAME read `unknown` -- a uname-only test is circular there.
kb_is_windows() {
  case "${OSTYPE:-}" in msys* | cygwin*) return 0 ;; esac
  case "$KB_UNAME" in MINGW* | MSYS* | CYGWIN*) return 0 ;; *) return 1 ;; esac
}

# Native Windows path (C:\x or C:/x) -> POSIX. cygpath when it exists, else a
# PURE-BASH fallback (C:\Users\First Last\p -> /c/Users/First Last/p) so a Git
# Bash without cygpath still resolves event paths. Anything else (a UNC
# \\server\share, an already-POSIX /c/x) passes through. No cut/tr: MSYS
# rewrites a native tr's lone `/` argument to `C:/Program Files/Git/`, which
# garbled every transcript path (KB 40411). ${x,} is bash 4+ -- Git Bash ships
# 5.x, and only a drive-letter path ever reaches that line.
kb_winpath() {
  case "${1:-}" in [A-Za-z]:\\* | [A-Za-z]:/*) ;; *)
    printf '%s' "${1:-}"
    return 0
    ;;
  esac
  _kbp=""
  if command -v cygpath >/dev/null 2>&1; then _kbp=$(cygpath -u "$1" 2>/dev/null) || _kbp=""; fi
  if [ -z "$_kbp" ]; then
    _kbp=${1//\\//}
    _kbp=${_kbp,}
    _kbp="/${_kbp:0:1}${_kbp:2}"
  fi
  printf '%s' "$_kbp"
}

# POSIX path -> native, for values Claude Code hands to CreateProcess (the hook
# command on Windows). cygpath -w when present; else derive from Git Bash's
# EXEPATH; else the bare exe name, which Windows resolves through PATH.
kb_nativepath() {
  _kbn=""
  if command -v cygpath >/dev/null 2>&1; then _kbn=$(cygpath -w "$1" 2>/dev/null) || _kbn=""; fi
  if [ -z "$_kbn" ] && [ -n "${EXEPATH:-}" ]; then
    case "$1" in */bash) _kbn="${EXEPATH%\\}\\usr\\bin\\bash.exe" ;; esac
  fi
  [ -n "$_kbn" ] || _kbn="$(basename "$1").exe"
  printf '%s' "$_kbn"
}

kb_detach_cmd() { # setsid is absent on Git Bash -- nohup is the detach fallback
  if command -v setsid >/dev/null 2>&1; then printf 'setsid'; else printf 'nohup'; fi
}

# A binary merely NAMED `timeout` is not enough: on Git Bash `command -v timeout`
# resolves to C:\Windows\System32\timeout.exe -- a WAIT utility that cannot run a
# command and errors on redirected stdin ("Input redirection is not supported").
# Using it would make every bounded call a silent no-op. Trust a candidate only if
# it behaves like GNU/BSD timeout: a coreutils --version, or a self-test that
# really bounds a command with stdin redirected. Else gtimeout, else a perl
# watchdog (Git Bash ships perl), else run unbounded rather than mis-invoke.
_kb_timeout_ok() {
  [ -n "${1:-}" ] || return 1
  "$1" --version 2>/dev/null | grep -qi coreutils && return 0
  "$1" 1 true </dev/null >/dev/null 2>&1
}
KB_TIMEOUT_BIN=""
KB_TIMEOUT_PROBED=0
kb_timeout() { # <seconds> cmd...
  if [ "$KB_TIMEOUT_PROBED" = 0 ]; then
    KB_TIMEOUT_PROBED=1
    for _kbt in "$(command -v timeout 2>/dev/null || true)" "$(command -v gtimeout 2>/dev/null || true)"; do
      [ -n "$_kbt" ] || continue
      if _kb_timeout_ok "$_kbt"; then
        KB_TIMEOUT_BIN="$_kbt"
        break
      fi
    done
  fi
  _kbd="$1"
  shift
  if [ -n "$KB_TIMEOUT_BIN" ]; then
    "$KB_TIMEOUT_BIN" "$_kbd" "$@"
  elif command -v perl >/dev/null 2>&1; then
    perl -e '
      my $t = shift @ARGV;
      my $pid = fork();
      if (!defined $pid) { exit 127; }   # fork failed: bail, do NOT exec unbounded
      if ($pid == 0)     { exec @ARGV or exit 127; }
      my $to = 0;
      local $SIG{ALRM} = sub { $to = 1; kill "TERM", $pid; };
      alarm $t;
      waitpid($pid, 0);
      my $rc = $?;
      alarm 0;
      exit 124 if $to;
      exit(($rc & 127) ? 128 + ($rc & 127) : ($rc >> 8));
    ' "$_kbd" "$@"
  else
    "$@"
  fi
}

# ---- JSON backend: jq on PATH -> jq beside the hooks -> $KB_JQ -> python3 ----
# KB_JQ_DIR1/KB_JQ_DIR2 are the co-location dirs the caller sets before probing
# (two separate vars, not a PATH-style list: a Windows path contains a colon).
KB_JQ_BIN=""
KB_PY_BIN=""
KB_JSON_PROBED=0
_kb_jq_ok() { [ -n "${1:-}" ] && [ -x "$1" ] && printf '{"a":1}' | "$1" -e . >/dev/null 2>&1; }
kb_json_probe() {
  if [ "$KB_JSON_PROBED" = 0 ]; then
    KB_JSON_PROBED=1
    for _kbj in "$(command -v jq 2>/dev/null || true)" "$(command -v jq.exe 2>/dev/null || true)" \
      "${KB_JQ_DIR1:-}/jq" "${KB_JQ_DIR1:-}/jq.exe" "${KB_JQ_DIR2:-}/jq" "${KB_JQ_DIR2:-}/jq.exe" \
      "${KB_JQ:-}"; do
      if _kb_jq_ok "$_kbj"; then
        KB_JQ_BIN="$_kbj"
        break
      fi
    done
    if [ -z "$KB_JQ_BIN" ]; then
      for _kbp in python3 python; do
        if command -v "$_kbp" >/dev/null 2>&1 && "$_kbp" -c 'import json' >/dev/null 2>&1; then
          KB_PY_BIN="$_kbp"
          break
        fi
      done
    fi
  fi
  [ -n "$KB_JQ_BIN" ] || [ -n "$KB_PY_BIN" ]
}

kb_json_get() { # <key>; JSON object on stdin -> that top-level value (or nothing)
  if [ -n "$KB_JQ_BIN" ]; then
    "$KB_JQ_BIN" -r --arg k "$1" '.[$k] // empty' 2>/dev/null
  else
    "$KB_PY_BIN" -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit(0)
v=d.get(sys.argv[1]) if isinstance(d,dict) else None
if v is None: sys.exit(0)
sys.stdout.write(v if isinstance(v,str) else json.dumps(v))' "$1" 2>/dev/null
  fi
}

kb_json_valid() { # <file> -- is it parseable JSON?
  if [ -n "$KB_JQ_BIN" ]; then
    "$KB_JQ_BIN" -e . "$1" >/dev/null 2>&1
  else
    "$KB_PY_BIN" -c 'import json,sys
json.load(open(sys.argv[1],encoding="utf-8"))' "$1" >/dev/null 2>&1
  fi
}

# Build a flat JSON object: kb_json_build <outfile|-> [KEY TYPE VALUE]...
# TYPE s=string  n=number/raw JSON  f=string read VERBATIM from a file (the
# chunk path: a ~900 KB payload must never travel as an argv).
kb_json_build() {
  _kbo="$1"
  shift
  if [ -n "$KB_JQ_BIN" ]; then
    _kba=()
    _kbf='{}'
    _kbi=0
    while [ "$#" -ge 3 ]; do
      _kbi=$((_kbi + 1))
      case "$2" in
        s) _kba+=(--arg "v$_kbi" "$3") ;;
        n) _kba+=(--argjson "v$_kbi" "$3") ;;
        f) _kba+=(--rawfile "v$_kbi" "$3") ;;
      esac
      _kbf="$_kbf + {\"$1\":\$v$_kbi}"
      shift 3
    done
    if [ "$_kbo" = "-" ]; then
      "$KB_JQ_BIN" -n "${_kba[@]}" "$_kbf"
    else
      "$KB_JQ_BIN" -n "${_kba[@]}" "$_kbf" >"$_kbo"
    fi
  else
    "$KB_PY_BIN" -c 'import json,sys
o=sys.argv[1]; a=sys.argv[2:]; d={}
for i in range(0,len(a)-2,3):
    k,t,v=a[i],a[i+1],a[i+2]
    if t=="s": d[k]=v
    elif t=="n": d[k]=json.loads(v)
    elif t=="f": d[k]=open(v,encoding="utf-8",errors="replace").read()
s=json.dumps(d,ensure_ascii=False)
sys.stdout.write(s+"\n") if o=="-" else open(o,"w",encoding="utf-8").write(s+"\n")' "$_kbo" "$@"
  fi
}

kb_urlencode() { # stdin -> percent-encoded (jq @uri / urllib.parse.quote agree)
  if [ -n "$KB_JQ_BIN" ]; then
    "$KB_JQ_BIN" -sRr @uri
  else
    "$KB_PY_BIN" -c 'import sys,urllib.parse
sys.stdout.write(urllib.parse.quote(sys.stdin.read(),safe=""))'
  fi
}

# The sudo-free remedy. NEVER says "apt install": the box that hits this has no
# root. jq is one static file, so every option below is a plain file copy.
kb_nojson_hint() {
  printf '%s\n' \
    "kb-session-flush: no JSON tool found -- the hooks need jq or python3, and this box has neither on PATH." \
    "Fix it WITHOUT sudo (jq is a single self-contained binary -- github.com/jqlang/jq/releases:" \
    "jq-linux-amd64, jq-macos-arm64, jq-windows-amd64.exe). Any ONE of:" \
    "  1. put it in ~/.local/bin/jq and chmod +x it (add ~/.local/bin to PATH)" \
    "  2. drop it next to the hooks: $HOME/.claude/hooks/jq   (jq.exe on Windows)" \
    "  3. point KB_JQ at it anywhere:   export KB_JQ=/path/to/jq" \
    "  4. or make any python3 reachable on PATH -- the hooks use it as a built-in fallback"
}

# A hook with no JSON backend cannot parse its event, but it must NOT die in
# silence (the bug class of rig case 12): one rate-limited line an hour into the
# flush log, phrased so the pre-brief's failure surfacing (which greps for
# NOT CONFIGURED) lifts it into the next session.
kb_nojson_warn() { # <tag: flush|brief|mcp-call>
  _kbh="$HOME/.claude/hooks"
  mkdir -p "$_kbh/state" 2>/dev/null || true
  _kbs="$_kbh/state/.nojson-${1:-hook}.stamp"
  _kbn=$(date +%s 2>/dev/null || echo 0)
  case "$_kbn" in '' | *[!0-9]*) _kbn=0 ;; esac
  _kbl=$(cat "$_kbs" 2>/dev/null || echo 0)
  case "$_kbl" in '' | *[!0-9]*) _kbl=0 ;; esac
  [ "$((_kbn - _kbl))" -ge 3600 ] || return 0
  printf '%s\n' "$_kbn" >"$_kbs" 2>/dev/null || true
  printf '%s %s NOT CONFIGURED: no JSON tool (jq or python3) on this box -- the KB hooks cannot parse Claude Code events, so this session was NOT captured. Fix without sudo: drop a static jq in ~/.local/bin or in %s, or set KB_JQ=/path/to/jq.\n' \
    "$(date -Is 2>/dev/null || date)" "${1:-hook}" "$_kbh" >>"$_kbh/flush-session.log" 2>/dev/null || true
}
# .kbproject: its first line is the name of the folder's project. A line of which nothing
# is left in a project's name (the rule of kb_slugify) names nothing.
kb_declared_name() { # <dir> -> that line; 1 = the folder has no usable one
  [ -n "$1" ] && [ -f "$1/.kbproject" ] || return 1
  _kbdn=$(head -n1 "$1/.kbproject" 2>/dev/null | tr -d '\r' | cut -c1-64)
  [ -n "$(printf '%s' "$_kbdn" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | tr -d '-')" ] || return 1
  printf '%s' "$_kbdn"
}
# Without git, the nearest .kbproject in a folder or above it counts for everything
# below. Never one in $HOME, /tmp or $TMPDIR itself or at the top of a Windows drive: it
# would name every stray folder there. Inside a git repository only the one at its root
# counts, so callers ask git first. Where git cannot answer (it is not installed, or the
# repository belongs to somebody else), the search ends at the .git, and a folder that is
# gone is not searched: neither may be filed under the tree above it.
kb_declared_dir() { # <dir> -> the folder whose .kbproject applies; 1 = there is none
  [ -d "$1" ] || return 1
  _kbdd="${1%/}"
  while [ -n "$_kbdd" ]; do
    case "$_kbdd" in /[A-Za-z]) return 1 ;; esac
    for _kbds in "${HOME:-/}" /tmp "${TMPDIR:-/tmp}"; do
      [ ! "$_kbdd" -ef "$_kbds" ] || return 1
    done
    if kb_declared_name "$_kbdd" >/dev/null; then
      printf '%s' "$_kbdd"
      return 0
    fi
    [ ! -e "$_kbdd/.git" ] || return 1
    case "$_kbdd" in */*) _kbdd="${_kbdd%/*}" ;; *) return 1 ;; esac
  done
  return 1
}
# <<< END KB PORTABLE BLOCK v1 <<<

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOKS="$HOME/.claude/hooks"
mkdir -p "$HOOKS"
HOOK="$HOOKS/flush-session-to-kb.sh"
CFG="$HOME/.claude/kb-flush.env"
SETTINGS="$HOME/.claude/settings.json"

# Co-location dirs the JSON probe searches after PATH: a jq the operator dropped
# beside the hooks (or one a previous install put there) and one shipped with the
# skill itself.
KB_JQ_DIR1="$HOOKS"
KB_JQ_DIR2="$SKILL_DIR"
kb_json_probe || {
  kb_nojson_hint >&2
  exit 1
}
if [ -n "$KB_JQ_BIN" ]; then JSON_MODE="jq ($KB_JQ_BIN)"; else JSON_MODE="python3 fallback ($KB_PY_BIN) -- no jq found"; fi

# settings.json is read BEFORE anything is changed: a file that cannot be parsed can only be
# corrected by its owner, and until then no hook can be registered in it. Empty counts as {},
# and a byte-order mark (Windows editors) is fine; both JSON tools must judge alike here.
kb_settings_verdict() { # -> why settings.json cannot be used, or nothing; may fail instead
  if [ -n "$KB_JQ_BIN" ]; then
    "$KB_JQ_BIN" -rs 'if length == 0 or (length == 1 and (.[0] | type) == "object")
      then empty else "it is not one JSON object" end' "$SETTINGS"
  else
    "$KB_PY_BIN" -c 'import json, sys
try:
    with open(sys.argv[1], encoding="utf-8-sig") as fh:
        text = fh.read()
    if text.strip() and not isinstance(json.loads(text), dict):
        print("it is not one JSON object")
except Exception as e:
    print(str(e) or repr(e))' "$SETTINGS"
  fi
}
SETTINGS_WHY=""
# What the tool says on stderr counts only when it failed, and then the last line: many print a
# warning at every start (a locale, a library, JQ_COLORS), and that says nothing about the file.
if [ -e "$SETTINGS" ] && ! SETTINGS_WHY=$(kb_settings_verdict 2>/dev/null); then
  SETTINGS_WHY=$(kb_settings_verdict 2>&1 >/dev/null | tail -n 1) || true
  SETTINGS_WHY=${SETTINGS_WHY:-the JSON tool failed on it}
fi
if [ -n "$SETTINGS_WHY" ]; then
  echo "settings: $SETTINGS cannot be used: $SETTINGS_WHY" >&2
  echo "settings: nothing was changed, and the KB hooks are NOT registered -- correct that file, then run this again" >&2
  exit 1
fi

# ------------------------------------------------ THE CHECKPOINT TRUST STAMP
# Written ONCE, BEFORE any hook is copied into place, and never overwritten
# (wave C, proposal_v2 C1/C9; rig case 37). Offset checkpoints are never deleted
# by the hooks any more, so "no offset file" has exactly two meanings: a
# transcript that started AFTER this stamp is genuinely new and drains from 0;
# one that started BEFORE it was worked by an older hook that deleted its
# checkpoint after a full drain, so a from-0 send would RESEND the whole
# session -- the flush hook refuses those (`unseeded`) until the owner seeds
# them (`kb-flush-backfill.sh --seed <sid> <bytes|current>`). Re-running the
# installer must therefore never move the stamp forward: `set -C` (noclobber)
# makes the write create-only at the filesystem level, and the [ -e ] guard
# keeps the summary line honest. ISO-8601 UTC, the same shape the transcript's
# first-record timestamp carries, so the hook compares the two as strings.
STATE="$HOOKS/state"
mkdir -p "$STATE"
STAMP="$STATE/.checkpoints-trusted-since"
if [ -r "$STAMP" ]; then
  STAMP_NOTE="kept $(head -c 40 "$STAMP" 2>/dev/null | tr -d '\r\n' || true)"
elif [ -e "$STAMP" ]; then
  # Present but unreadable (a root-owned stamp from a sudo'd run, a mode 000
  # accident): it is still the box's stamp -- never replace it, never let the
  # read kill the install under set -e.
  STAMP_NOTE="kept (unreadable -- fix its permissions; the hook needs to read it)"
else
  _stamp_ts=$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u)
  (
    set -C
    printf '%s\n' "$_stamp_ts" >"$STAMP"
  ) 2>/dev/null || true
  STAMP_NOTE="written $_stamp_ts (pre-existing transcripts need --seed before they drain; see SKILL.md)"
fi

# Each script gets its place with a rename: a hook that starts in this very moment finds the old
# one or the new one, never half of one.
place() { # <name> [optional]
  [ -z "${2:-}" ] || [ -f "$SKILL_DIR/$1" ] || return 0
  install -m 0755 "$SKILL_DIR/$1" "$HOOKS/.$1.$$" && mv -f "$HOOKS/.$1.$$" "$HOOKS/$1"
}
place flush-session-to-kb.sh
BRIEF="$HOOKS/kb-session-brief.sh"
place kb-session-brief.sh
# Completion notifications. OPTIONAL and inert by default: notify-complete.sh does
# nothing at all unless ~/.claude/notify.env names a channel, so installing it
# costs one process spawn per response and never fails a session. turn-start.sh
# stamps the turn so the notice can carry a duration.
NOTIFY="$HOOKS/notify-complete.sh"
TURNSTART="$HOOKS/turn-start.sh"
place notify-complete.sh optional
place turn-start.sh optional
place kb-mcp-call.sh
# THE ONLY THING REGISTERED WITH CLAUDE CODE (2026-08-06). Claude Code on Windows
# has an open upstream bug (GH #77078 + siblings): with MORE THAN ONE hook on one
# event, only one of the processes gets the event JSON on stdin and the rest read
# empty. We used to put two hooks on UserPromptSubmit (recall + turn stamp), so on
# Windows recall regularly ran with no prompt -- printing nothing, exactly like a
# healthy empty KB. The dispatcher reads stdin ONCE and fans the same bytes out to
# the event's scripts itself, which is the documented workaround.
DISPATCH="$HOOKS/kb-hook-dispatch.sh"
place kb-hook-dispatch.sh
# The backfill sweep. NOT A HOOK -- it is installed but deliberately registered
# for NO event in settings.json: it is an owner-run recovery that walks every
# transcript on the box and pushes each one's unflushed remainder through the
# hook above. A freshly (re-)onboarded machine has a disk full of sessions the
# hooks never saw, and until this shipped that recovery was a manual per-file
# hook-firing. Optional like the notify pair, so an older skill directory still
# installs.
BACKFILL="$HOOKS/kb-flush-backfill.sh"
place kb-flush-backfill.sh optional
# The self-update. NOT A HOOK -- registered for no event: a starting session runs it (--auto),
# and it runs this installer when the KB has signed a new release of these scripts. By hand it
# is the one command that brings a machine up to date.
UPDATE="$HOOKS/update.sh"
place update.sh optional
# Session mail (docs/SESSION_MAIL.md). NOT A HOOK: a session runs it itself. It comes
# with the hooks so that every machine has the same version, and the pre-brief tells
# each session about it ("kb-mail.sh note").
MAIL="$HOOKS/kb-mail.sh"
place kb-mail.sh optional

# What the flush hook before this one refused, the new one may know how to send: a fork, since
# December 2026. But the mark of a refusal keeps the gate at the end of a turn shut, so an old
# mark would go on refusing for a hook that is gone. Without it the new hook decides once itself.
rm -f "$STATE"/*.unseeded 2>/dev/null || true

# Co-locate the jq we just used NEXT TO THE HOOKS (originally a Windows fix, KB
# item 496: Claude Code may have inherited a PATH from before jq was installed).
# Extended to every platform for the no-sudo case: the operator drops ONE static
# jq anywhere we can find it and the installer pins it where the hooks always
# look. Keeps the source name, so jq.exe stays jq.exe on Windows.
if [ -n "$KB_JQ_BIN" ] && [ -f "$KB_JQ_BIN" ]; then
  JQ_DEST="$HOOKS/$(basename "$KB_JQ_BIN")"
  if [ "$KB_JQ_BIN" != "$JQ_DEST" ]; then
    cp -f "$KB_JQ_BIN" "$JQ_DEST" 2>/dev/null && chmod 0755 "$JQ_DEST" 2>/dev/null || true
  fi
fi

# Discover an existing KB MCP registration (url + bearer) from ~/.claude.json so
# a machine already connected to the KB via `claude mcp` needs zero extra config.
# Prefers a server named 'kb'; else the first http server whose url ends in /mcp
# and carries a bearer. Prints "url<TAB>token" or nothing.
_discover_mcp() {
  local cj="$HOME/.claude.json"
  [ -f "$cj" ] || return 0
  if [ -n "$KB_JQ_BIN" ]; then
    "$KB_JQ_BIN" -r '
      (.mcpServers // {}) | to_entries
      | map(select((.key | test("kb|knowledge"; "i"))
          and (.value | type == "object")
          and ((.value.url // "") | endswith("/mcp"))
          and ((.value.headers.Authorization // "") | test("Bearer"))))
      | (.[0].value // empty)
      | [.url, (.headers.Authorization | sub("^Bearer +"; ""))] | @tsv
    ' "$cj" 2>/dev/null
  else
    "$KB_PY_BIN" - "$cj" <<'PY' 2>/dev/null
import json, re, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
for k, v in (d.get("mcpServers") or {}).items():
    if not isinstance(v, dict) or not re.search("kb|knowledge", k, re.I):
        continue
    url = v.get("url") or ""
    auth = (v.get("headers") or {}).get("Authorization") or ""
    if url.endswith("/mcp") and re.search("Bearer", auth):
        sys.stdout.write(url + "\t" + re.sub("^Bearer +", "", auth) + "\n")
        break
PY
  fi
}

# Locate a claude CLI for CONNECTOR mode (PATH, then common install spots,
# then the VS Code extension bundle).
_find_claude() {
  command -v claude 2>/dev/null && return 0
  for c in "$HOME/.local/bin/claude" "$HOME/.claude/local/claude"; do
    [ -x "$c" ] && {
      echo "$c"
      return 0
    }
  done
  ls -1t "$HOME"/.vscode-server/extensions/anthropic.claude-code-*/resources/native-binary/claude \
    2>/dev/null | head -1
}

# ---------------------------------------------------------------- ENROLMENT
# KB_ENROL_CODE turns setup into one command: the code is exchanged for THIS
# machine's own credential and written straight into the config, so no bearer is
# ever pasted by hand (or left sitting in a chat transcript that the session
# hooks would then flush into the KB).
#
# On a machine that is set up already, a code is for ONE MORE PROJECT: only that
# project's line in kb-tokens.env is written. kb-flush.env stays, because an
# enrolment must not silently replace a working transport. The code is sent as a
# BEARER, never in a URL or a request body, so it cannot leak through a proxy
# access log. A code that brings no token is never passed over in silence: ENROL_WHY
# holds the reason, and the run ends with exit 3.
ENROL_WHY=""
ENROL_NOT="KB_ENROL_CODE was NOT used"
ENROL_NEW=0    # 1 = this run writes kb-flush.env
ENROL_PERSON=0 # 1 = the token is a person's, not this machine's own
STOPPED=0      # 1 = kb-flush.env was moved away, which stops the hooks
MODE=""
TOKENS="$HOME/.claude/kb-tokens.env"
kb_env_text() { # FILE KEY -> the value on the key's last line, read WITHOUT running the file
  [ -f "$1" ] || return 0
  tr -d '\r' 2>/dev/null <"$1" | sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$2=//p" |
    tail -n 1 | sed 's/[[:space:]].*$//' | tr -d "\"'" || true
}
# The machine's name in the KB. The token proves it, and a second machine of the same name
# would take over the first one's token. So machines that share a host name (Git Bash and
# WSL on one PC, cloned VMs) get their own: KB_MACHINE, exported or in kb-flush.env.
kb_machine() {
  _kbm="${KB_MACHINE:-$(kb_env_text "$CFG" KB_MACHINE)}"
  printf '%s' "${_kbm:-$(hostname 2>/dev/null || echo machine)}"
}
# Is the KB_TOKEN_<PROJECT> that stands there now the machine's own (<project>@<machine>), and
# does it still work? Only such a token proves the machine to session mail, so mail is asked.
# 22 is curl's exit for a refusal. Without an answer the token counts as good: it is kept.
kb_own_token() { # PROJECT KEY
  _kbot=$(kb_env_text "$TOKENS" "$2")
  [ -n "$_kbot" ] || return 1
  _kbor=0
  printf 'ipv4\nheader = "Authorization: Bearer %s"\n' "$_kbot" |
    curl -fsS -K - --max-time 8 "${KB_REST_URL%/}/api/mail/whoami?project=$1" >/dev/null 2>&1 || _kbor=$?
  [ "$_kbor" != 22 ]
}
# >>> KB STORE TOKEN v1 -- one text in install.sh and flush-session-to-kb.sh (test_capture_funnel.py)
# kb-tokens.env is replaced as a whole and can hold the tokens of a dozen projects. So:
# * One run at a time, because two sessions may add a project each at the same moment. The shell
#   itself makes the lock (noclobber), not mkdir: the one of the newest Ubuntu versions lets two
#   racers in. A lock that is still there after 5 s was left by a run that died.
# * Every other line is copied as the shell of the hooks reads it. One line that PowerShell
#   appended makes the file binary to grep, which then prints nothing at all.
# * The rename comes after everything was written. The file is 0600 from its first byte:
#   install(1) sets the mode, and `>` and mv keep it.
kb_store_token() { # KEY TOKEN -> 0 = stored; else kb-tokens.env is as it was
  _kbtn=0
  until (
    set -C
    : >"$TOKENS.lock"
  ) 2>/dev/null || [ "$_kbtn" -ge 25 ]; do
    _kbtn=$((_kbtn + 1))
    sleep 0.2 2>/dev/null || sleep 1
  done
  _kbtr=0
  install -m 600 /dev/null "$TOKENS.$$" && (
    if [ -f "$TOKENS" ]; then
      while IFS= read -r _kbtl || [ -n "$_kbtl" ]; do
        case "$_kbtl" in "$1="*) continue ;; esac
        printf '%s\n' "$_kbtl" || exit 1
      done <"$TOKENS" || exit 1
    fi
    printf '%s=%s\n' "$1" "$2" || exit 1
  ) >"$TOKENS.$$" && mv -f "$TOKENS.$$" "$TOKENS" || _kbtr=1
  rm -f "$TOKENS.$$" "$TOKENS.lock" 2>/dev/null || true
  return "$_kbtr"
}
# <<< KB STORE TOKEN v1
# The hooks source both files. Check the whole string before the shell drops trailing newlines.
kb_enrol_token() {
  if [ -n "$KB_JQ_BIN" ]; then
    # By the numbers of the characters: some builds of jq have no regular expressions.
    "$KB_JQ_BIN" -sj 'select(length == 1) | .[0].token | strings |
      select(length == 47 and startswith("kbg_") and (explode | map(. == 45 or . == 95 or
        (. > 47 and . < 58) or (. > 64 and . < 91) or (. > 96 and . < 123)) | all))'
  else
    "$KB_PY_BIN" -c 'import json,re,sys
token=json.load(sys.stdin).get("token")
if isinstance(token,str) and re.fullmatch(r"kbg_[A-Za-z0-9_-]{43}",token):
    sys.stdout.write(token)'
  fi
}
if [ -n "${KB_ENROL_CODE:-}" ]; then
  if [ -z "${KB_REST_URL:-}" ]; then
    ENROL_WHY="KB_REST_URL is not set, so there is no KB to send it to"
  elif ! command -v curl >/dev/null 2>&1; then
    ENROL_WHY="curl is missing"
  elif [ -f "$CFG" ]; then
    # Redeeming spends the code, so first ask whether this machine could use the token.
    _kbcu=$(kb_env_text "$CFG" KB_REST_URL)
    if [ -n "$(kb_env_text "$CFG" KB_DIR)" ]; then
      ENROL_WHY="this machine writes into the KB itself (LOCAL mode: KB_DIR in $CFG) and needs no token"
    elif [ -z "$_kbcu" ]; then
      ENROL_WHY="this machine sends through the claude.ai connector or over MCP (no KB_REST_URL in $CFG), and a code is for REST only. To change that for the whole machine, move that file away and run the same block again; every other project here then needs a code of its own"
    elif [ "${_kbcu%/}" != "${KB_REST_URL%/}" ]; then
      ENROL_WHY="this machine sends to $_kbcu ($CFG), and the code is for $KB_REST_URL. If that is the same KB, run this again with KB_REST_URL=$_kbcu; if not, move that file and $TOKENS away first"
    fi
  fi
  if [ -z "$ENROL_WHY" ]; then
    # PRE-REDEMPTION FETCHES. /api/setup/notify.env admits the OWNER or an
    # UNREDEEMED enrolment code — deliberately NOT the project-scoped grantee
    # token the POST below returns — so these must run while the code is still
    # live. A GET does not spend it (rig case 17 pins that); only POST /api/enrol
    # redeems. Stashed now, written at the end with the other optional artefacts.
    # Best-effort (|| true): an optional convenience must never fail an install.
    # The WHOLE manifest is kept, not just its version: the stamp at the end is
    # written only after the per-file sha256 digests in it have been checked
    # against what actually landed in ~/.claude/hooks.
    PRE_MANIFEST=$(printf 'ipv4\nheader = "Authorization: Bearer %s"\n' "$KB_ENROL_CODE" \
      | curl -fsS -K - --max-time 8 "${KB_REST_URL%/}/api/setup/manifest.json" 2>/dev/null || true)
    # Notifications belong to setting a machine up, not to a further project.
    [ -f "$CFG" ] || PRE_NOTIFY=$(printf 'ipv4\nheader = "Authorization: Bearer %s"\n' "$KB_ENROL_CODE" \
      | curl -fsS -K - --max-time 8 "${KB_REST_URL%/}/api/setup/notify.env" 2>/dev/null || true)
    # The code travels as a BEARER on STDIN (curl -K -), never in argv: an
    # enrolment code is a credential, and argv is visible to every process on the
    # box via /proc/<pid>/cmdline. Never in the URL or the body either, so it
    # cannot land in a proxy access log. `ipv4` rides the same config so the
    # redeem POST takes the same pinned path as every other KB curl — during
    # the AAAA-only transient an unpinned enrol died on a doomed IPv6 connect
    # and the box came up with no credential at all (see setup_auth_config).
    # `|| ENROL_RC` and `|| true`: under set -e an unreachable KB, or an answer that
    # is no JSON, ended the whole run here without a word.
    ENROL_RC=0
    ENROL_OUT=$(printf 'ipv4\nheader = "Authorization: Bearer %s"\n' "$KB_ENROL_CODE" \
      | kb_timeout 30 curl -sS -K - --max-time 25 -X POST "${KB_REST_URL%/}/api/enrol" \
        -H "Content-Type: application/json" \
        -d "$(kb_json_build - machine s "$(kb_machine)")" 2>/dev/null) || ENROL_RC=$?
    ENROL_TOK=$(printf '%s' "$ENROL_OUT" | kb_enrol_token 2>/dev/null) || ENROL_TOK=""
    if [ -n "$ENROL_TOK" ]; then
      ENROL_NOT="the new token was NOT stored"
      ENROL_PROJ=$(printf '%s' "$ENROL_OUT" | kb_json_get project)
      # CARRY THE REDEEMED CREDENTIAL IN-PROCESS. The manifest and notify fetches
      # at the end of this script need a bearer, and on the default enrolment path
      # the credential is project-scoped: it is written to kb-tokens.env and NOT
      # to $CFG, so nothing sets KB_TOKEN in this shell. Those fetches fell back to
      # $KB_ENROL_CODE — which the POST above has just SPENT (redemption is single
      # use), so they authenticated with a dead credential and every enrolled box
      # came away with no .setup-version stamp and no notify.env. The one
      # credential this run definitely holds is the one it just redeemed; name it
      # explicitly instead of relying on a fallback that cannot work.
      KB_SETUP_BEARER="$ENROL_TOK"
      if [ -f "$CFG" ]; then
        ENROL_CFG="$CFG stays as it was"
        # A person's token carries all of that person's projects and names none, and
        # here it may not become the shared one: file it under the project it was asked for.
        [ -n "$ENROL_PROJ" ] || {
          ENROL_PERSON=1
          ENROL_PROJ=$(printf '%s' "$ENROL_OUT" | kb_json_get code_project)
        }
      else
        ENROL_NEW=1
        ENROL_CFG="wrote $CFG"
        MODE="REMOTE via ${KB_REST_URL%/}, enrolled with the one-time code"
        # 0600 at CREATION (install(1) sets the mode atomically) so the token is
        # never briefly world-readable under the default umask.
        install -m 600 /dev/null "$CFG"
        {
          echo "# KB session hooks (REMOTE) — enrolled $(date -Is 2>/dev/null || date)"
          echo "KB_REST_URL=${KB_REST_URL%/}"
          # Kept for the machine's next code. The hooks run this file: plain names only.
          case "${KB_MACHINE:-}" in '' | *[!A-Za-z0-9._-]*) ;; *) echo "KB_MACHINE=$KB_MACHINE" ;; esac
        } >"$CFG"
        chmod 600 "$CFG"
      fi
      # A scoped credential goes in kb-tokens.env under its project, so the hook
      # picks it for that project and other projects can be added beside it.
      # Only a credential with NO project (a grantee carrying its own grants)
      # belongs in the config of a new machine, as the shared fallback.
      if [ -n "$ENROL_PROJ" ]; then
        PKEY=KB_TOKEN_$(printf '%s' "$ENROL_PROJ" | tr '[:lower:]' '[:upper:]' | tr -c 'A-Z0-9' '_')
        if [ "$ENROL_PERSON" = 1 ] && kb_own_token "$ENROL_PROJ" "$PKEY"; then
          # The KB lets only its owner replace such a token, and session mail ends without it.
          ENROL_WHY="$PKEY in $TOKENS is this machine's own token and still works, so it stays. The new one carries the access of the person who asked for it, and session mail does not take it"
        elif kb_store_token "$PKEY" "$ENROL_TOK"; then
          echo "enrol:    project '$ENROL_PROJ' -> $PKEY in $TOKENS"
          [ "$ENROL_PERSON" = 0 ] ||
            echo "enrol:    it carries the access of the person who asked for it, and session mail does not take it"
        else
          ENROL_WHY="$TOKENS could not be written"
        fi
      elif [ "$ENROL_NEW" = 1 ]; then
        printf 'KB_TOKEN=%s\n' "$ENROL_TOK" >>"$CFG"
      else
        ENROL_WHY="the KB did not say for which project it is"
      fi
      ENROL_WHO=$(printf '%s' "$ENROL_OUT" | kb_json_get principal)
      echo "enrol:    redeemed${ENROL_WHO:+ (principal: $ENROL_WHO)}; $ENROL_CFG"
      ENROL_WARN=$(printf '%s' "$ENROL_OUT" | kb_json_get warning)
      [ -z "$ENROL_WARN" ] || echo "enrol:    WARNING: $ENROL_WARN" >&2
    else
      # DISTINGUISH THE FAILURE. This printed one message for every path —
      # network error, timeout, JSON parse failure, refusal — which made a
      # working request indistinguishable from a bad code and cost a user hours
      # (KB 1198). The response body is still never echoed: it is a credential
      # channel. Only the server's own error TEXT is surfaced, which carries no
      # secret.
      ENROL_ERR=$(printf '%s' "$ENROL_OUT" | kb_json_get error || true)
      ENROL_DET=$(printf '%s' "$ENROL_OUT" | kb_json_get detail || true)
      if [ -n "$ENROL_ERR$ENROL_DET" ]; then
        ENROL_WHY="the KB refused this code: ${ENROL_ERR:-$ENROL_DET}"
      elif [ "$ENROL_RC" != 0 ] || [ -z "$ENROL_OUT" ]; then
        ENROL_WHY="NO RESPONSE from $KB_REST_URL — network, DNS or the wrong URL (curl exit $ENROL_RC)"
      else
        ENROL_WHY="unreadable response from $KB_REST_URL (not JSON or invalid token)"
      fi
    fi
    # Sent, so no more use to the fetches further down. One that was NOT sent still is: it is
    # good at the KB that these scripts came from, and what is installed is checked there.
    unset ENROL_TOK ENROL_OUT KB_ENROL_CODE
  fi
fi

if [ -n "$ENROL_WHY" ] && [ ! -f "$CFG" ]; then
  # An attempted-and-failed enrolment is NOT an unconfigured machine: writing the
  # REMOTE placeholder here is what made a broken install look finished. It names
  # KB_REST_URL=https://api.example.com with an empty token, which reads as a
  # successful install and captures nothing forever.
  echo "enrol:    KB_ENROL_CODE was NOT used: $ENROL_WHY" >&2
  echo "enrol:    NOT configuring this machine — fix the code or the URL and re-run" >&2
  echo "config:   left unwritten (enrolment failed)" >&2
  # EXIT NON-ZERO, DELIBERATELY. This used to fail only by ACCIDENT: the summary
  # below referenced an unset $MODE and `set -u` killed the script. Defaulting
  # MODE — so a real diagnosis is not replaced by an unbound-variable trace —
  # turned that crash into a SILENT SUCCESS, which rig case 17 caught at once.
  # An installer that could not configure the machine must say so in its EXIT
  # CODE, not merely in its output: callers script this (KB 1198).
  exit 3
elif [ ! -f "$CFG" ] && [ -n "${KB_SETUP_MANIFEST_FILE:-}" ]; then
  # Only an update brings that list, and it updates machines that are set up. Whoever stopped the
  # hooks, maybe while this update was running already, gets no new settings: they would start
  # everything again, and nobody would know.
  STOPPED=1
  MODE="not there: the hooks are stopped, and an update does not start them again"
elif [ ! -f "$CFG" ]; then
  # Create the config with owner-only perms BEFORE the bearer token is written.
  # Under the default umask 022 a plain '>' redirect would create $CFG as 0644,
  # leaving KB_TOKEN world-readable in the window before the chmod below — and
  # permanently 0644 if the installer is interrupted between write and chmod.
  # install(1) sets the mode atomically at creation; the '>' rewrites below keep
  # it (redirection to an existing file does not change its mode). (LOW-3)
  install -m 600 /dev/null "$CFG"
  KB_DIR_GUESS="${KB_DIR:-$HOME/kb/repo}" # where docs/INSTALL.md puts it
  [ -n "${KB_DIR:-}" ] || [ -f "$KB_DIR_GUESS/pyproject.toml" ] || KB_DIR_GUESS="$HOME/data-server"
  MCP_LINE="$(_discover_mcp || true)"
  CLAUDE_BIN_FOUND="$(_find_claude || true)"
  if [ -f "$KB_DIR_GUESS/pyproject.toml" ] && command -v uv >/dev/null 2>&1; then
    {
      echo "# KB session-flush (LOCAL)"
      echo "KB_DIR=$KB_DIR_GUESS"
      echo "UV=$(command -v uv)"
    } >"$CFG"
    MODE="LOCAL enqueue via $KB_DIR_GUESS"
  elif [ -n "$MCP_LINE" ]; then
    MURL=$(printf '%s' "$MCP_LINE" | cut -f1)
    MTOK=$(printf '%s' "$MCP_LINE" | cut -f2)
    {
      echo "# KB session hooks (MCP) — reuses your 'claude mcp' KB registration"
      echo "KB_MCP_URL=$MURL"
      echo "KB_TOKEN=$MTOK"
    } >"$CFG"
    MODE="MCP via $MURL (auto-discovered from your claude mcp registration)"
  elif [ -n "$CLAUDE_BIN_FOUND" ]; then
    # Zero-config: the claude.ai KB connector bridged into Claude Code carries
    # the auth (cloud-held OAuth). Hooks relay through headless `claude -p` —
    # small chunks (the model is the data path) and each flush costs Claude
    # usage; switch to MCP/REST modes for heavy sessions.
    {
      echo "# KB session hooks (CONNECTOR) — via the claude.ai KB connector, no token"
      echo "KB_CONNECTOR=1"
      echo "CLAUDE_BIN=$CLAUDE_BIN_FOUND"
      echo "# KB_CONNECTOR_CHUNK=24000   # bytes per relayed chunk (= one model call)"
      echo "# KB_CONNECTOR_MAX=240000    # bytes per mid-session firing"
      echo "# KB_CONNECTOR_SESSION_MAX=2000000  # ABSOLUTE ceiling per firing."
      echo "#   CONNECTOR spends one model call per chunk, so a very large session"
      echo "#   cannot be relayed this way. Above this, only the most RECENT bytes"
      echo "#   are sent and the rest is dropped with a loud NOT CAPTURED log line."
      echo "#   For big sessions use a bearer transport (KB_MCP_URL/KB_REST_URL)."
    } >"$CFG"
    MODE="CONNECTOR via $CLAUDE_BIN_FOUND (claude.ai KB connector; zero config)"
  else
    {
      echo "# KB session-flush (REMOTE) — set KB_TOKEN and confirm the URL:"
      echo "KB_REST_URL=https://api.example.com"
      echo "KB_TOKEN="
    } >"$CFG"
    MODE="REMOTE — edit $CFG (set KB_TOKEN) then re-run"
  fi
  chmod 600 "$CFG"
else
  [ "$ENROL_NEW" = 1 ] || MODE="kept existing $CFG"
fi

SETTINGS_NEW=0
[ -f "$SETTINGS" ] || {
  SETTINGS_NEW=1
  echo '{}' >"$SETTINGS"
}
# Windows/Git Bash (KB item 496): Claude Code spawns hooks as exe+args, not via
# a shell, so a bare .sh path never runs — register bash.exe as the command with
# the script as its argument.
#
# WHICH bash.exe (KB 40411). Git's LAUNCHER, <git root>\bin\bash.exe, when it
# exists: it sets MSYSTEM and puts /mingw64/bin:/usr/bin on PATH before starting
# bash. The raw MSYS usr\bin\bash.exe (what `cygpath -w "$(command -v bash)"`
# names) starts a NON-login shell on the bare WINDOWS PATH, where uname/cut/tr/
# awk/grep are missing or native look-alikes -- every hook then garbled its
# transcript path and exited in silence. The root comes from `cygpath -w /`,
# else Git Bash's $EXEPATH. The existence test uses the DRIVE form (/c/...), not
# cygpath -u: cygpath maps a path under the MSYS root through the mount table,
# where /bin IS /usr/bin, so it would call a launcher present on a standalone
# MSYS2 that has none. No launcher => today's value: kb_nativepath, which falls
# back to $EXEPATH\usr\bin\bash.exe, then to a bare "bash.exe" (resolved
# through the Windows PATH), when cygpath is absent.
BASHW=""
if kb_is_windows; then
  BASHW="$(kb_nativepath "$(command -v bash)")"
  _kbroot=""
  if command -v cygpath >/dev/null 2>&1; then _kbroot=$(cygpath -w / 2>/dev/null) || _kbroot=""; fi
  [ -n "$_kbroot" ] || _kbroot="${EXEPATH:-}"
  _kblaunch="${_kbroot%\\}\\bin\\bash.exe"
  case "$_kblaunch" in [A-Za-z]:\\*)
    _kbldrv=${_kblaunch//\\//}
    _kbldrv=${_kbldrv,}
    _kbldrv="/${_kbldrv:0:1}${_kbldrv:2}"
    if [ -x "$_kbldrv" ]; then BASHW="$_kblaunch"; fi
    ;;
  esac
fi

# Register the DISPATCHER, and ONLY the dispatcher, once per event (idempotent:
# any prior copy removed first) while preserving other hooks the user has. The
# brief hook runs on every kind of start and decides itself what to say: a resumed,
# compacted or forked session gets only the note about its session mail.
#
# TIMEOUTS are per event and unchanged, except UserPromptSubmit: it now runs BOTH
# children in one process (5 s turn stamp + 35 s recall), so its bound is 40.
#
# MIGRATION. `ours` must recognise the dispatcher in EITHER registration form AND
# every LEGACY per-script entry this installer has ever written, or a re-install
# on an old box leaves the previous brief entry beside the new dispatcher and
# recall FIRES TWICE per prompt (two searches, two injected blocks, two budgets).
# Legacy entries name the script in `command` (POSIX) or in `args[0]` (Windows);
# the dispatcher's POSIX `command` is "<path> <event>", so it is matched by
# prefix rather than equality.
#
# An entry may hold hooks of the user beside ours, in any order: only ours are taken
# out, and the entry goes only when nothing is left in it.
#
# The jq and python3 implementations below MUST produce byte-identical
# settings.json for the same input -- rig case 20 runs the installer once per
# backend and diffs the result.
tmp="$STATE/.settings.$$"
install -m 600 /dev/null "$tmp" # `env` in the settings can hold keys
SETTINGS_RC=0
if [ -n "$KB_JQ_BIN" ]; then
  # <event> <matcher> <timeout> -> one settings.json entry, in the exec form
  # Windows needs (Claude Code spawns hooks via CreateProcess, not a shell, so a
  # bare .sh never runs there) or a single command string everywhere else.
  kb_entry() {
    if [ -n "$BASHW" ]; then
      "$KB_JQ_BIN" -n --arg b "$BASHW" --arg d "$DISPATCH" --arg ev "$1" --arg m "$2" --argjson t "$3" \
        '{matcher:$m,hooks:[{type:"command",command:$b,args:[$d,$ev],timeout:$t}]}'
    else
      "$KB_JQ_BIN" -n --arg d "$DISPATCH" --arg ev "$1" --arg m "$2" --argjson t "$3" \
        '{matcher:$m,hooks:[{type:"command",command:($d+" "+$ev),timeout:$t}]}'
    fi
  }
  pre_entry=$(kb_entry PreCompact "" 15)
  end_entry=$(kb_entry SessionEnd "" 15)
  start_entry=$(kb_entry SessionStart "startup|clear|resume|compact|fork" 35)
  ups_entry=$(kb_entry UserPromptSubmit "" 40)
  ask_entry=$(kb_entry PreToolUse "AskUserQuestion|ExitPlanMode" 10)
  stop_entry=$(kb_entry Stop "" 15)
  "$KB_JQ_BIN" -s --argjson pre "$pre_entry" --argjson sessend "$end_entry" --argjson start "$start_entry" \
    --argjson ups "$ups_entry" --argjson ask "$ask_entry" --argjson stop "$stop_entry" \
    --arg d "$DISPATCH" --arg c "$HOOK" --arg bc "$BRIEF" --arg nc "$NOTIFY" --arg tc "$TURNSTART" '
    # A non-array under an event key is malformed, and `// []` would NOT catch
    # it -- jq map()s an object over its VALUES, so the jq branch used to keep
    # garbage the python branch dropped. Same rule in both, explicitly.
    def arr: if type == "array" then . else [] end;
    def ours: # one hook of an entry
      (if type == "object" then . else {} end) as $h
      | (if (($h.command // "") | type) == "string" then ($h.command // "") else "" end) as $cc
      | (if (($h.args // []) | type) == "array" and (($h.args // []) | length) > 0
         then ($h.args[0]) else "" end) as $a0
      | (if ($a0 | type) == "string" then $a0 else "" end) as $aa
      | ([$d, $c, $bc, $nc, $tc] | map(select(. != ""))) as $known
      | (($known | index($cc)) != null)
        or (($known | index($aa)) != null)
        or ($cc | startswith($d + " "));
    def others: # the entries of an event without our hooks
      arr | map(
        if type == "object" and (.hooks | type) == "array" and (.hooks | map(ours) | any)
        then (.hooks |= map(select(ours | not))) | select((.hooks | length) > 0)
        else . end);
    (.[0] // {})
    | .hooks = (if (.hooks | type) == "object" then .hooks else {} end)
    | .hooks.PreCompact = ((.hooks.PreCompact | others) + [$pre])
    | .hooks.SessionEnd = ((.hooks.SessionEnd | others) + [$sessend])
    | .hooks.SessionStart = ((.hooks.SessionStart | others) + [$start])
    | .hooks.UserPromptSubmit = ((.hooks.UserPromptSubmit | others) + [$ups])
    | .hooks.PreToolUse = ((.hooks.PreToolUse | others) + [$ask])
    | .hooks.Stop = ((.hooks.Stop | others) + [$stop])
  ' "$SETTINGS" >"$tmp" || SETTINGS_RC=$?
else
  "$KB_PY_BIN" - "$SETTINGS" "$tmp" "$HOOK" "$BRIEF" "$BASHW" "$NOTIFY" "$TURNSTART" "$DISPATCH" <<'PY' || SETTINGS_RC=$?
import json, sys

src, tmp, hook, brief, bashw = sys.argv[1:6]
notify = sys.argv[6] if len(sys.argv) > 6 else ""
turnstart = sys.argv[7] if len(sys.argv) > 7 else ""
dispatch = sys.argv[8] if len(sys.argv) > 8 else ""
text = open(src, encoding="utf-8-sig").read()
data = json.loads(text) if text.strip() else {}


def entry(event, matcher, timeout):
    """Same shape, same KEY ORDER as the jq branch (byte-identical output)."""
    inner = {"type": "command"}
    if bashw:
        inner["command"] = bashw
        inner["args"] = [dispatch, event]
    else:
        inner["command"] = dispatch + " " + event
    inner["timeout"] = timeout
    return {"matcher": matcher, "hooks": [inner]}


# Every path this installer has ever registered, in either field. Empties are
# dropped: a "" in here would match a foreign entry that simply has no command.
KNOWN = [p for p in (dispatch, hook, brief, notify, turnstart) if p]


def ours(hook):
    """One hook of an entry."""
    if not isinstance(hook, dict):
        return False
    cmd = hook.get("command")
    cmd = cmd if isinstance(cmd, str) else ""
    args = hook.get("args")
    first = args[0] if isinstance(args, list) and args else ""
    first = first if isinstance(first, str) else ""
    if cmd in KNOWN or first in KNOWN:
        return True
    return bool(dispatch) and cmd.startswith(dispatch + " ")


def others(entries):
    """The entries of an event without our hooks."""
    kept = []
    for item in entries if isinstance(entries, list) else []:
        inner = item.get("hooks") if isinstance(item, dict) else None
        if isinstance(inner, list) and any(ours(h) for h in inner):
            item["hooks"] = [h for h in inner if not ours(h)]
            if not item["hooks"]:
                continue
        kept.append(item)
    return kept


hooks = data.get("hooks")
if not isinstance(hooks, dict):
    hooks = {}
data["hooks"] = hooks
for ev, matcher, timeout in (
    ("PreCompact", "", 15),
    ("SessionEnd", "", 15),
    ("SessionStart", "startup|clear|resume|compact|fork", 35),
    # 40 = the turn stamp (5) plus the recall budget (35); one process now runs
    # both, because two hooks on one event is what the Windows stdin bug eats.
    ("UserPromptSubmit", "", 40),
    # Only the tools that open a dialog: a dialog that stays open holds the session up.
    ("PreToolUse", "AskUserQuestion|ExitPlanMode", 10),
    # Stop fires when Claude finishes responding. This is what tells you a long
    # run is done on a machine you have walked away from — and it was the piece
    # missing from every REMOTE box: the notify hook existed only where it had
    # been hand-placed, so notifications looked "flaky" when they were simply
    # absent (2026-07-31). Inert unless notify.env names a channel.
    ("Stop", "", 15),
):
    hooks[ev] = others(hooks.get(ev)) + [entry(ev, matcher, timeout)]

with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, indent=2, ensure_ascii=False)
    fh.write("\n")
PY
fi
if [ "$SETTINGS_RC" != 0 ] || [ ! -s "$tmp" ]; then
  rm -f "$tmp"
  echo "settings: $SETTINGS could not be rewritten and stays as it was -- this run has NOT registered the KB hooks" >&2
  exit 1
fi
# Put it in place with a rename, so that a run which dies half-way leaves the old file whole.
# It is the file BEHIND a symlink that is replaced (a dotfiles repository), with the mode it
# had; `readlink -f` is missing on older macOS. A copy of the file as it was stays beside it.
SETTINGS_FILE="$SETTINGS"
_kbsn=0
while [ -L "$SETTINGS_FILE" ] && [ "$_kbsn" -lt 20 ]; do
  _kbsn=$((_kbsn + 1))
  _kbsl=$(readlink "$SETTINGS_FILE")
  case "$_kbsl" in
    /*) SETTINGS_FILE="$_kbsl" ;;
    *) SETTINGS_FILE="$(dirname "$SETTINGS_FILE")/$_kbsl" ;;
  esac
done
SETTINGS_NOTE=""
if ! cmp -s "$tmp" "$SETTINGS_FILE" 2>/dev/null; then
  _kbsm=$(stat -c %a "$SETTINGS_FILE" 2>/dev/null || stat -f %Lp "$SETTINGS_FILE" 2>/dev/null || echo 600)
  _kbsf="" # what could not be written. -f: the copy of a read-only file is read-only too
  [ "$SETTINGS_NEW" = 1 ] || cp -pf "$SETTINGS_FILE" "$SETTINGS.kb-bak" || _kbsf="its copy $SETTINGS.kb-bak"
  [ -n "$_kbsf" ] || { install -m "$_kbsm" "$tmp" "$SETTINGS_FILE.kbtmp.$$" &&
    mv -f "$SETTINGS_FILE.kbtmp.$$" "$SETTINGS_FILE"; } || _kbsf="it"
  if [ -n "$_kbsf" ]; then
    rm -f "$tmp" "$SETTINGS_FILE.kbtmp.$$" 2>/dev/null || true
    echo "settings: $SETTINGS_FILE stays as it was: $_kbsf could not be written -- this run has NOT registered the KB hooks" >&2
    exit 1
  fi
  [ "$SETTINGS_NEW" = 1 ] || SETTINGS_NOTE="; the file as it was: $SETTINGS.kb-bak"
fi
rm -f "$tmp"

# Record WHICH version was installed, so kb-session-brief.sh can tell at session
# start whether the server has moved on. Without a stamp the brief reports
# "unversioned", which is correct and still actionable for hooks that predate
# this. Best-effort: a machine that cannot reach the manifest is still installed.
#
# VERIFIED BEFORE STAMPED (2026-08-14, review #3 P1). The stamp used to record
# the manifest's version without ever looking at what this run had actually put
# in $HOOKS — so a partial or corrupted install (a truncated copy, a Git Bash
# checkout with autocrlf rewriting every LF) stamped itself current, and that
# stamp SILENCED the staleness banner, the one channel that would have reported
# the breakage. The manifest already carries a sha256 per served file: each
# installed hook is re-hashed and compared, the stamp is written only on a full
# match, and any mismatch strips an existing stamp too — an old stamp sitting
# over corrupted files is the same silence.

# The bearer these last two fetches use, in priority order, and stated ONCE so
# both calls cannot drift: the credential this run just redeemed (the enrolment
# path, where nothing else sets KB_TOKEN in this shell), then a KB_TOKEN the
# operator already had, and only then the raw enrolment code as a last resort for
# a server that does not hand back a token. Emitted as a curl config on STDIN, so
# no credential ever appears in argv (/proc/<pid>/cmdline, `ps`).
# `ipv4` pins these fetches to the A record like every other KB curl config
# (see kb_curl_auth_config in the hooks): the AAAA record resolves first on
# this network and IPv6 egress fails, so an unpinned install curl dies on a
# doomed IPv6 connect during an AAAA-only transient. Emitted BEFORE the bearer
# guard, so a bearer-less config still carries the pin.
setup_auth_config() { # -> curl config on stdout; bearer-less when we have nothing
  printf 'ipv4\n'
  _sab="${KB_SETUP_BEARER:-${KB_TOKEN:-${KB_ENROL_CODE:-}}}"
  [ -n "$_sab" ] || return 0
  printf 'header = "Authorization: Bearer %s"\n' "$_sab"
}

# Use the same digest tools as update.sh, including shasum on a Mac.
kb_sha256() { # <file> -> lowercase hex digest (empty when no backend exists)
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" 2>/dev/null | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1
  else
    _kbsp="$KB_PY_BIN"
    if [ -z "$_kbsp" ]; then
      for _kbsq in python3 python; do
        if command -v "$_kbsq" >/dev/null 2>&1; then
          _kbsp="$_kbsq"
          break
        fi
      done
    fi
    [ -n "$_kbsp" ] || return 0
    "$_kbsp" -c 'import hashlib,sys
print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1" 2>/dev/null
  fi
}

# update.sh brings the list of what it fetched (KB_SETUP_MANIFEST_FILE): a signed release may be
# older than what the KB serves now. .setup-release is the second in which that release was
# signed (KB_SETUP_RELEASED). Without a release it is now, because what the KB serves now is newer
# than every release up to now. update.sh installs nothing by itself that was signed before that.
# In an update nothing else is taken from the KB: only that list and its files were signed.
if [ -n "${KB_REST_URL:-}" ] && [ -n "${KB_SETUP_MANIFEST_FILE:-}${PRE_MANIFEST:-}${KB_SETUP_BEARER:-}${KB_TOKEN:-}${KB_ENROL_CODE:-}" ]; then
  # `|| true` is load-bearing: with `set -e`, a 404 from an older server (curl
  # exit 22) would abort the WHOLE install over an optional stamp. Versioning is
  # a convenience; it must never be able to break the thing it describes.
  if [ -n "${KB_SETUP_MANIFEST_FILE:-}" ]; then
    _manifest=$(cat "$KB_SETUP_MANIFEST_FILE" 2>/dev/null || true)
  else
    _manifest="${PRE_MANIFEST:-}"
    [ -n "$_manifest" ] || _manifest=$(setup_auth_config | curl -fsS -K - --max-time 8 \
      "${KB_REST_URL%/}/api/setup/manifest.json" 2>/dev/null || true)
  fi
  _v=$(printf '%s' "$_manifest" | kb_json_get version || true)
  if [ -z "$_v" ]; then
    # An enrolment-less LOCAL install, or an older/unreachable server: there is
    # no manifest to verify against. Same outcome as before this check existed
    # — no stamp — but SAID, in one line, instead of silently skipped.
    echo "version:  no manifest available -- installed hooks not verified, no version stamped"
    [ -z "${KB_SETUP_RELEASED:-}" ] || exit 1
  elif ! _hash=$(kb_sha256 "$HOOK") || [ -z "$_hash" ]; then
    if [ -n "${KB_SETUP_RELEASED:-}" ]; then
      echo "verify:   cannot check the signed files, no version stamped" >&2
      exit 1
    fi
    # Only an unsigned setup can record a version without a digest.
    printf '%s\n' "$_v" >"$HOOKS/.setup-version" 2>/dev/null || true
    printf '%s\n' "${KB_SETUP_RELEASED:-$(date +%s)}" >"$HOOKS/.setup-release" 2>/dev/null || true
    echo "version:  $_v (recorded UNVERIFIED -- no sha256 backend on this box)"
  else
    _vfiles=$(printf '%s' "$_manifest" | kb_json_get files || true)
    _vbad=0
    # Every hook asset this installer manages. install.sh itself is served in
    # the manifest but never copied into $HOOKS, so it is not checked here.
    for _hf in flush-session-to-kb.sh kb-session-brief.sh kb-mcp-call.sh \
      kb-hook-dispatch.sh notify-complete.sh turn-start.sh kb-flush-backfill.sh update.sh \
      kb-mail.sh; do
      _want=$(printf '%s' "$_vfiles" | kb_json_get "$_hf" || true)
      if [ -f "$HOOKS/$_hf" ]; then
        _got=$(kb_sha256 "$HOOKS/$_hf") || _got=""
        if [ -z "$_want" ]; then
          _vbad=1
          echo "verify:   MISMATCH $_hf -- the manifest carries no hash for it (installed $(printf '%.12s' "$_got"))" >&2
        elif [ "$_got" != "$_want" ]; then
          _vbad=1
          echo "verify:   MISMATCH $_hf -- expected $(printf '%.12s' "$_want"), got $(printf '%.12s' "$_got")" >&2
        fi
      elif [ -n "$_want" ]; then
        _vbad=1
        echo "verify:   MISMATCH $_hf -- the manifest ships it but it never landed in ~/.claude/hooks" >&2
      fi
    done
    if [ "$_vbad" = 0 ]; then
      printf '%s\n' "$_v" >"$HOOKS/.setup-version" 2>/dev/null || true
      printf '%s\n' "${KB_SETUP_RELEASED:-$(date +%s)}" >"$HOOKS/.setup-release" 2>/dev/null || true
      echo "version:  $_v (every installed hook verified against the manifest sha256; recorded in $HOOKS/.setup-version)"
    else
      # UNVERSIONED, deliberately — and strip any stamp an earlier run left:
      # a stale stamp over corrupted files silences the staleness banner, which
      # is the exact trust gap this check closes. The banner reports an
      # unversioned box honestly, so the failure stays visible every session.
      rm -f "$HOOKS/.setup-version" "$HOOKS/.setup-release" 2>/dev/null || true
      echo "verify:   INSTALLED HOOKS DO NOT MATCH THE SERVER -- .setup-version NOT stamped; this box stays UNVERSIONED until a clean re-install" >&2
      echo "verify:   (an every-file mismatch is usually CRLF mangling -- Git Bash autocrlf rewrites LF; re-fetch the scripts with curl and re-run)" >&2
    fi
  fi
fi

# From now on the scripts keep themselves up to date: update.sh learns the KB's public key, once,
# and says how it goes on. Best-effort, like the stamp.
if [ -f "$UPDATE" ] && [ -n "${KB_REST_URL:-}" ] && [ -n "${KB_SETUP_BEARER:-${KB_TOKEN:-}}" ]; then
  KB_TOKEN="${KB_SETUP_BEARER:-$KB_TOKEN}" KB_REST_URL="${KB_REST_URL%/}" \
    "${BASH:-bash}" "$UPDATE" --trust </dev/null || true
fi

# ------------------------------------------------------------ THE SWEEP TIMER
# The sweep (`kb-flush-backfill.sh --auto`) is what drains transcripts whose
# session never fired another hook: a killed terminal, a crashed IDE, a laptop
# that slept through SessionEnd. Two triggers run it -- the hooks' own
# piggyback (every box, no scheduler) and, on Linux, a `systemd --user` timer
# rendered here from a heredoc (no new served asset). GATES, in order: not on
# Windows (Git Bash has no user manager; SHARING.md documents an optional
# schtasks line, never executed by this installer), KB_SWEEP_TIMER=1 (default;
# 0 opts out), KB_SWEEP_INTERVAL >= 60 (0 is the documented OFF switch for the
# sweep -- an `OnUnitActiveSec=0s` timer would be a back-to-back loop), the
# INSTALLED backfill must understand `--auto` (a box that received these hooks
# before the sweep rewrite would otherwise run a unit that exits 2 every tick
# while this line said `scheduled`; the gate self-heals on the next install),
# `systemctl --user` must ANSWER (`degraded` is an answer -- the owner box
# reports it -- so the exit code is ignored and only the state word counts;
# the `--auto` probe sits after it so a permanent reason wins over a transient
# one), and the unit directory must be writable. Everything else is best-effort:
# EVERY systemctl call is `|| true`, the heredocs render into a private temp
# dir (never into a directory systemd scans, and a write failure there cannot
# abort the install under set -e), and the unit files are byte-identical
# across runs (copied only when they differ) so a re-install never churns
# them. Paths inside the unit are double-quoted -- systemd's Exec= quoting --
# so a HOME with a space (rig case 24) does not word-split at run time.
# Rendered AFTER the .setup-version stamp, and this block never WRITES
# kb-flush.env. Exactly ONE `sweep:` line is printed.
#
# THE OFF SWITCH LIVES IN kb-flush.env TOO. The hooks source that file, so a
# `KB_SWEEP_INTERVAL=0` line there already stopped the piggyback -- but this
# installer (and update.sh, which execs it) read only the environment, so an
# update silently re-enabled a timer the owner had contained (rm1, KB 49064).
# A knob UNSET in the environment is therefore read from $CFG -- by GREP, NEVER
# by sourcing: the file holds bearer tokens, and a line such as
# `KB_SWEEP_INTERVAL=$(cmd)` must not run here. Accepted: `KEY=N`,
# `export KEY=N`, optional matching quotes, a trailing ` # comment`; the LAST
# assignment wins; a non-numeric value warns once without echoing it. Nothing
# from the file is printed but the digits parsed. A non-numeric INTERVAL
# (off/no/false/disabled...) is OFF -- the hooks' piggyback already stops on
# one (`[ off -gt 0 ]` fails), so a default of 1800 here re-enabled a timer the
# box had switched off -- and so is a non-numeric TIMER: only `1` turns the
# timer on, from either source. Either is named `<non-numeric>`, never echoed:
# a contained box must never fail OPEN on a word. The environment
# always wins over the file (update.sh, which sources the file before exec'ing
# this, saves and restores the caller's KB_SWEEP_* around that source).
SWEEP_INTERVAL="${KB_SWEEP_INTERVAL:-1800}"
kb_cfg_knob() { # KEY -> KB_CFG_KNOB=<digits from ${CFG}'s last KEY= line> | '', KB_CFG_NAN=1 if non-numeric
  KB_CFG_KNOB=""
  KB_CFG_NAN=0
  [ -n "${CFG:-}" ] && [ -f "$CFG" ] && [ -r "$CFG" ] || return 0
  _kbl=$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$CFG" 2>/dev/null | tail -n 1 2>/dev/null | tr -d '\r' || true)
  [ -n "$_kbl" ] || return 0
  _kbv=${_kbl#*"$1="}
  _kbv=$(printf '%s' "$_kbv" | sed -e 's/[[:space:]][[:space:]]*#.*$//' -e 's/[[:space:]]*$//' 2>/dev/null || true)
  case "$_kbv" in
    \"*\") _kbv=${_kbv#\"} && _kbv=${_kbv%\"} ;;
    \'*\') _kbv=${_kbv#\'} && _kbv=${_kbv%\'} ;;
  esac
  case "$_kbv" in
    '') ;;
    *[!0-9]*) KB_CFG_NAN=1 ;;
    *) KB_CFG_KNOB=$_kbv ;;
  esac
}
SWEEP_SRC_I=""
if [ -z "${KB_SWEEP_INTERVAL:-}" ]; then
  kb_cfg_knob KB_SWEEP_INTERVAL
  if [ "$KB_CFG_NAN" = 1 ]; then
    echo "warning:  KB_SWEEP_INTERVAL in kb-flush.env is not a whole number -- treated as OFF (0 is the off switch; seconds set the cadence)" >&2
    SWEEP_INTERVAL="<non-numeric>"
    SWEEP_SRC_I=" in kb-flush.env"
  elif [ -n "$KB_CFG_KNOB" ]; then
    SWEEP_INTERVAL=$KB_CFG_KNOB
    SWEEP_SRC_I=" in kb-flush.env"
  fi
fi
# Exported, a word is OFF too (the hooks see the same value); never echoed.
case "$SWEEP_INTERVAL" in *[!0-9]*) SWEEP_INTERVAL="<non-numeric>" ;; esac
SWEEP_TIMER="${KB_SWEEP_TIMER:-1}"
SWEEP_SRC_T=""
if [ -z "${KB_SWEEP_TIMER:-}" ]; then
  kb_cfg_knob KB_SWEEP_TIMER
  if [ "$KB_CFG_NAN" = 1 ]; then
    echo "warning:  KB_SWEEP_TIMER in kb-flush.env is not a whole number -- treated as OFF (only 1 turns the timer on)" >&2
    SWEEP_TIMER="<non-numeric>"
    SWEEP_SRC_T=" in kb-flush.env"
  elif [ -n "$KB_CFG_KNOB" ]; then
    SWEEP_TIMER=$KB_CFG_KNOB
    SWEEP_SRC_T=" in kb-flush.env"
  fi
fi
SWEEP_UNITD="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SWEEP_STATE=""
SWEEP_OFF=0
# KB_SWEEP_INTERVAL=0 (or a non-numeric value) turns the PIGGYBACK off too
# (the hooks read the same knob), so no line may then claim "the piggyback
# still runs the sweep" -- the Windows and KB_SWEEP_TIMER reasons name the
# interval instead (rm1 prints the KB_SWEEP_TIMER=0 line during its rollout
# with KB_SWEEP_INTERVAL=0 in the file). 1-59 is NOT off: the timer is not
# scheduled (60 s is its floor) and is disabled if running, but the hooks'
# piggyback still fires a sweep every N s -- the line says exactly that.
SWEEP_OFFTXT=""
SWEEP_LOWTXT=""
if [ "$SWEEP_INTERVAL" = "<non-numeric>" ] || [ "$SWEEP_INTERVAL" -eq 0 ] 2>/dev/null; then
  SWEEP_OFFTXT="KB_SWEEP_INTERVAL=$SWEEP_INTERVAL${SWEEP_SRC_I}; the sweep is off -- 0 disables it, the floor is 60s"
elif [ "$SWEEP_INTERVAL" -lt 60 ] 2>/dev/null; then
  SWEEP_LOWTXT="KB_SWEEP_INTERVAL=$SWEEP_INTERVAL${SWEEP_SRC_I} is under the timer's 60s floor; the hooks' piggyback trigger still runs the sweep every ${SWEEP_INTERVAL}s"
fi
if [ "$STOPPED" = 1 ]; then # what the settings say about the timer cannot be read now
  SWEEP_NOTE="left as it is (the hooks are stopped)"
elif kb_is_windows; then
  if [ -n "$SWEEP_OFFTXT" ]; then
    SWEEP_NOTE="not scheduled (Windows; $SWEEP_OFFTXT)"
  else
    SWEEP_NOTE="not scheduled (Windows: the hooks' piggyback trigger runs the sweep; see SHARING.md for the optional schtasks line)"
  fi
elif [ "$SWEEP_TIMER" != "1" ]; then
  SWEEP_OFF=1
  if [ -n "$SWEEP_OFFTXT$SWEEP_LOWTXT" ]; then
    SWEEP_NOTE="not scheduled (KB_SWEEP_TIMER=${SWEEP_TIMER}${SWEEP_SRC_T}; $SWEEP_OFFTXT$SWEEP_LOWTXT)"
  else
    SWEEP_NOTE="not scheduled (KB_SWEEP_TIMER=${SWEEP_TIMER}${SWEEP_SRC_T}; the hooks' piggyback trigger still runs the sweep)"
  fi
elif [ -n "$SWEEP_OFFTXT$SWEEP_LOWTXT" ]; then
  SWEEP_OFF=1
  SWEEP_NOTE="not scheduled ($SWEEP_OFFTXT$SWEEP_LOWTXT)"
elif ! command -v systemctl >/dev/null 2>&1; then
  SWEEP_NOTE="not scheduled (no systemctl on this box; the hooks' piggyback trigger runs the sweep)"
else
  SWEEP_STATE=$(systemctl --user is-system-running 2>/dev/null | head -n1 | tr -cd 'a-z-' || true)
  if [ -z "$SWEEP_STATE" ] || [ "$SWEEP_STATE" = "offline" ]; then
    SWEEP_NOTE="not scheduled (systemctl --user is not answering${SWEEP_STATE:+: $SWEEP_STATE}; the hooks' piggyback trigger runs the sweep)"
  elif ! grep -q -- '--auto' "$BACKFILL" 2>/dev/null; then
    SWEEP_NOTE="not scheduled (the installed kb-flush-backfill.sh has no --auto yet; re-run install.sh after update.sh brings the sweep rewrite -- the hooks' piggyback trigger runs the sweep meanwhile)"
  elif ! { mkdir -p "$SWEEP_UNITD" 2>/dev/null && [ -d "$SWEEP_UNITD" ] && [ -w "$SWEEP_UNITD" ]; }; then
    SWEEP_NOTE="not scheduled (could not write $SWEEP_UNITD; the hooks' piggyback trigger runs the sweep)"
  else
    SWEEP_BASH=$(command -v bash 2>/dev/null || echo /usr/bin/bash)
    SWEEP_TOUCH=$(command -v touch 2>/dev/null || echo /usr/bin/touch)
    _swrender=0
    _swdir=$(mktemp -d "${TMPDIR:-/tmp}/kb-flush-sweep.XXXXXX" 2>/dev/null) || _swdir=""
    if [ -n "$_swdir" ] && [ -d "$_swdir" ]; then
      _swrender=1
      # KillMode=process: a drain still holding its session lock at unit exit
      # is not killed mid-chunk. Persistent=true: a missed window fires at the
      # next boot (proposal_v2 C9). OnStartupSec=10min anchors the timer to the
      # USER MANAGER's own start: on a Linger=no box the manager stops at
      # logout and restarts at the next login, where OnBootSec is long past and
      # OnUnitActiveSec has no base, so the timer sat 'elapsed' with NEXT n/a
      # (rm1, 2026-09-29 -> 10-11, KB 49064). OnActiveSec=10min anchors it to
      # the TIMER's own activation, which systemd re-bases on every start and
      # restart -- the only anchor a long-running manager still honours: with
      # Persistent=true the timer loads its last trigger from the stamp file, so
      # a past OnBootSec / OnStartupSec counts as a spent one-shot, and
      # OnUnitActiveSec has no base until kb-flush-sweep.service itself has run
      # in this manager (the piggyback runs the script, never the service).
      # PATH carries ~/.local/bin so an owner-box `uv` mint resolves; a fleet
      # box simply falls to NEEDS TOKEN.
      { cat >"$_swdir/kb-flush-sweep.service" <<EOF
[Unit]
Description=KB session-flush sweep (kb-flush-backfill.sh --auto)

[Service]
Type=oneshot
KillMode=process
TimeoutStartSec=45min
NoNewPrivileges=true
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStartPre=$SWEEP_TOUCH "$STATE/.sweep.trigger"
ExecStart=$SWEEP_BASH "$HOOKS/kb-flush-backfill.sh" --auto
EOF
      } 2>/dev/null || _swrender=0
      { cat >"$_swdir/kb-flush-sweep.timer" <<EOF
[Unit]
Description=KB session-flush sweep every ${SWEEP_INTERVAL}s

[Timer]
OnBootSec=10min
OnStartupSec=10min
OnActiveSec=10min
OnUnitActiveSec=${SWEEP_INTERVAL}s
RandomizedDelaySec=120
AccuracySec=1min
Persistent=true
Unit=kb-flush-sweep.service

[Install]
WantedBy=timers.target
EOF
      } 2>/dev/null || _swrender=0
    fi
    _swchanged=0
    if [ "$_swrender" = 1 ]; then
      for _swu in service timer; do
        if ! cmp -s "$_swdir/kb-flush-sweep.$_swu" "$SWEEP_UNITD/kb-flush-sweep.$_swu" 2>/dev/null; then
          install -m 0644 "$_swdir/kb-flush-sweep.$_swu" "$SWEEP_UNITD/kb-flush-sweep.$_swu" 2>/dev/null && _swchanged=1 || true
        fi
      done
    fi
    [ -n "$_swdir" ] && rm -rf "$_swdir" 2>/dev/null || true
    if [ "$_swrender" = 1 ] && [ -f "$SWEEP_UNITD/kb-flush-sweep.timer" ] && [ -f "$SWEEP_UNITD/kb-flush-sweep.service" ]; then
      systemctl --user daemon-reload >/dev/null 2>&1 || true
      _swen=0
      systemctl --user enable --now kb-flush-sweep.timer >/dev/null 2>&1 || _swen=$?
      if [ "$_swen" = 0 ]; then
        # A CHANGED unit pair gets a restart: `enable --now` is a no-op on a
        # timer that is already active (an 'elapsed' one stays elapsed), and a
        # unit edit takes effect only when the timer is started again. The
        # restart re-bases OnActiveSec, so the timer next fires ~10 min after
        # this install (plus RandomizedDelaySec) even on a manager that has
        # been up for weeks -- what an update adding OnActiveSec relies on. A
        # first `enable --now` starts it, which re-bases it the same way. The
        # change test is the byte compare above: any new line is a change.
        if [ "$_swchanged" = 1 ]; then
          systemctl --user restart kb-flush-sweep.timer >/dev/null 2>&1 || true
        fi
        SWEEP_NOTE="scheduled (kb-flush-sweep.timer every ${SWEEP_INTERVAL}s, user manager $SWEEP_STATE$([ "$_swchanged" = 1 ] && printf '; unit files rendered' || printf '; unit files unchanged'))"
      else
        SWEEP_NOTE="not scheduled (systemctl --user enable --now kb-flush-sweep.timer failed rc=$_swen; unit files rendered in $SWEEP_UNITD -- re-run that command by hand; the hooks' piggyback trigger runs the sweep meanwhile)"
      fi
    else
      SWEEP_NOTE="not scheduled (could not write the unit files under $SWEEP_UNITD; the hooks' piggyback trigger runs the sweep)"
    fi
    # A user manager without linger stops with the last login, and so does the
    # timer. FYI only -- the piggyback trigger covers the logged-in case anyway.
    if command -v loginctl >/dev/null 2>&1; then
      _swling=$(loginctl show-user "${USER:-$(id -un 2>/dev/null)}" -p Linger --value 2>/dev/null || true)
      case "$_swling" in
        yes | '') ;;
        *) echo "linger:   loginctl reports Linger=$_swling -- the sweep timer stops when you log out; \`loginctl enable-linger\` keeps it running (optional)" ;;
      esac
    fi
  fi
fi
# A switch that says OFF must leave the timer off, not merely un-enabled: an
# earlier install (or a hand `enable`) left it running while this line said
# `not scheduled`, and an update is exactly when a contained box gets here.
# Only the off switches (KB_SWEEP_TIMER != 1, KB_SWEEP_INTERVAL 0 or non-numeric,
# from the environment or kb-flush.env) and an interval under the timer's 60 s
# floor reach this; a timer that is neither enabled nor
# active is not touched, so a box that never had one sees no systemctl change.
# With NO answer (no user bus, or no systemctl) nothing can be disabled here;
# if the timer's enablement link is still on disk, one `hint:` line says so
# rather than letting `not scheduled` read as "the timer is off".
_swie=""
_swia=""
SWEEP_HINT=""
if [ "$SWEEP_OFF" = 1 ] && command -v systemctl >/dev/null 2>&1; then
  _swie=$(systemctl --user is-enabled kb-flush-sweep.timer 2>/dev/null | head -n1 | tr -cd 'a-z-' || true)
  _swia=$(systemctl --user is-active kb-flush-sweep.timer 2>/dev/null | head -n1 | tr -cd 'a-z-' || true)
  case "$_swie:$_swia" in
    enabled*:* | *:active | *:activating | *:reloading)
      _swdis=0
      systemctl --user disable --now kb-flush-sweep.timer >/dev/null 2>&1 || _swdis=$?
      if [ "$_swdis" = 0 ]; then
        SWEEP_NOTE="${SWEEP_NOTE%)}; kb-flush-sweep.timer was ${_swie:-?}/${_swia:-?} -- disabled now)"
      else
        SWEEP_NOTE="${SWEEP_NOTE%)}; systemctl --user disable --now kb-flush-sweep.timer failed rc=$_swdis -- run it by hand)"
      fi
      ;;
  esac
fi
if [ "$SWEEP_OFF" = 1 ] && [ -z "$_swie" ] && [ -z "$_swia" ] &&
  { [ -e "$SWEEP_UNITD/timers.target.wants/kb-flush-sweep.timer" ] || [ -L "$SWEEP_UNITD/timers.target.wants/kb-flush-sweep.timer" ]; }; then
  SWEEP_HINT="hint:     kb-flush-sweep.timer is still enabled ($SWEEP_UNITD/timers.target.wants) and systemctl --user did not answer -- run 'systemctl --user disable --now kb-flush-sweep.timer' from a login session"
fi
echo "sweep:    $SWEEP_NOTE"
[ -z "$SWEEP_HINT" ] || echo "$SWEEP_HINT"

# Discover the notification channel from the KB host. The owner should never
# have to paste a token into a chat: a credential typed into a session is
# captured by the flush hooks being installed here and ends up in the KB. 404
# simply means notifications are not configured server-side, which is fine — the
# hooks stay inert and this install is unaffected. `|| true` because an optional
# convenience must never be able to fail an install (a 404 is curl exit 22 and
# `set -e` would abort the whole thing). Not with a code that was not used: it is
# for a further project, and does not turn notifications on. And not in an update:
# the Stop hook runs this file as a script, and nobody has signed it.
if [ -z "$ENROL_WHY" ] && [ -z "${KB_SETUP_MANIFEST_FILE:-}" ] && [ -n "${KB_REST_URL:-}" ] && [ -n "${KB_SETUP_BEARER:-}${KB_TOKEN:-}${KB_ENROL_CODE:-}" ]; then
  _notify="${PRE_NOTIFY:-}"
  [ -n "$_notify" ] || _notify=$(setup_auth_config | curl -fsS -K - --max-time 8 \
    "${KB_REST_URL%/}/api/setup/notify.env" 2>/dev/null || true)
  if [ -n "$_notify" ]; then
    _nf="$HOME/.claude/notify.env"
    if [ -f "$_nf" ]; then
      echo "notify:   $_nf already exists — left alone (delete it to re-fetch)"
    else
      # The umask is scoped to a SUBSHELL (the LOW-3 discipline): the file is
      # 0600 from its first byte, and the installer's own umask is not silently
      # rewritten for whatever runs after this block.
      (
        umask 077
        printf '%s' "$_notify" > "$_nf"
      )
      chmod 600 "$_nf" 2>/dev/null || true
      # The token is never echoed — only that a channel was configured.
      echo "notify:   $_nf written (completion notifications enabled)"
    fi
  fi
fi

# MODE is only assigned on the paths that actually configure a transport. A
# FAILED enrolment skips all of them and then died here on `set -u` — the
# installer crashed on its own summary line while reporting the real problem,
# turning a clear "could not enrol" into an unbound-variable trace. Default it
# so the diagnosis survives the failure that produced it.
MODE="${MODE:-UNCONFIGURED — no transport was set up}"
echo "hook:     $HOOK"
echo "brief:    $BRIEF (SessionStart -> pre-brief; UserPromptSubmit -> per-prompt KB recall)"
[ ! -f "$MAIL" ] || echo "mail:     $MAIL (messages between Claude sessions; run it with --help)"
echo "dispatch: $DISPATCH (the ONLY hook registered per event; it fans stdin out)"
echo "config:   $CFG  ($MODE)"
echo "json:     $JSON_MODE"
echo "settings: $SETTINGS  (PreCompact + SessionEnd + SessionStart + UserPromptSubmit + PreToolUse + Stop registered$SETTINGS_NOTE)"
echo "stamp:    $STAMP  ($STAMP_NOTE)"
if [ -f "$BACKFILL" ]; then
  echo "backfill: $BACKFILL  (the sweep; NOT registered as a hook -- run by the timer above and by the hooks' piggyback trigger)"
  echo
  echo "transcripts that predate the stamp have no trusted checkpoint and are NOT drained until you seed them:"
  if grep -q -- '--seed' "$BACKFILL" 2>/dev/null; then
    echo "  $BACKFILL                           # the table: which transcripts are unseeded/ready/flushed"
    echo "  $BACKFILL --seed <sid> current      # 'already captured up to here' (or an explicit byte offset)"
  else
    echo "  $BACKFILL                           # the table (dry run)"
    echo "  # this backfill predates --seed: run update.sh once the sweep rewrite lands. Do NOT --push it -- it resends from 0."
  fi
fi
echo
echo "smoke test (feeds a fake PreCompact event to the hook):"
echo "  T=\$(ls -t \"\$HOME\"/.claude/projects/*/*.jsonl | head -1)"
echo "  printf '{\"transcript_path\":\"%s\",\"cwd\":\"%s\",\"session_id\":\"smoke\"}' \"\$T\" \"\$PWD\" | $HOOK"
# The expected markers are the ones the hook REALLY writes. The old hint said
# "mcp … ok | remote … http=202" — no code path has ever emitted either string,
# so anyone following it grepped for a marker that cannot appear and concluded a
# working install had failed. MCP and REMOTE share one branch and both log "flush".
echo "  sleep 2 && tail -3 $HOOKS/flush-session.log"
echo "  # expect one of:  local <proj> ok bytes=N (offset N/N)      [LOCAL]"
echo "  #                 flush <proj> ok bytes=N (offset X/Y)      [MCP or REMOTE]"
echo "  #                 connector <proj> ok bytes=N (offset X/Y)  [CONNECTOR]"
echo "  # 'ok' means fully drained; 'partial' means more bytes follow next firing."
if [ -n "$ENROL_WHY" ]; then # on a machine that was set up before: last, where it is seen
  echo
  echo "enrol:    $ENROL_NOT: $ENROL_WHY" >&2
  echo "enrol:    the hooks are installed all the same, and this machine's tokens are as they were" >&2
  exit 3
fi
