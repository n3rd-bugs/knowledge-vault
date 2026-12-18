#!/usr/bin/env bash
# CASE: a folder tree without git can name its project, and all four scripts agree.
# PINS: without git, the nearest .kbproject in the folder or above it names the project
#       (kb_declared_dir in the portable block; kb-mail.sh has the rule in its own words).
#       Field case (2026-12-18, KB 97327): a session in ~/UpWork/UpWork, a folder of loose
#       files with several repositories in it, was filed under whichever repository its
#       first commands touched, and then refused for want of a token.
#         * the session is pinned to the declared name, also when later records are in a
#           repository (how=kbproject), from a folder below it too;
#         * a repository inside such a folder keeps its own name: git comes first, and
#           where git cannot answer, or the folder is gone, the tree above does not count;
#         * a .kbproject in $HOME, /tmp or $TMPDIR itself names nothing, and one without a
#           letter or digit in its first line is as good as none;
#         * the capture hook, the brief, the sweep's table and kb-mail.sh say the same.
#       Source: kb_declared_name and kb_declared_dir; kb_pin_project and kb_firing_mintable
#       in flush-session-to-kb.sh; bf_project_of in kb-flush-backfill.sh.
. /rig/lib.sh

new_home nogit
stub_reset
local_stub
cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"
install_hooks >/dev/null
mkdir -p "$HOOKS/state"
printf '2000-01-01T00:00:00Z\n' >"$HOOKS/state/.checkpoints-trusted-since"

mkrepo() { mkdir -p "$1"; (cd "$1" && git init -q && git config user.email a@b.c && git config user.name t) >/dev/null 2>&1; }
mktx() { # <transcript> <first cwd> [a later cwd]
  mkdir -p "$(dirname "$1")"
  "$RIG_PY" - "$1" "$2" "${3:-}" <<'PY'
import json, sys
path, cwd, later = sys.argv[1:4]
with open(path, "w", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "user", "cwd": cwd, "timestamp": "2099-01-01T00:00:00Z", "text": "hi"}) + "\n")
    for i in range(12):
        rec = {"type": "user", "i": i, "text": "line %d" % i}
        if later and i == 3:
            rec["cwd"] = later
        fh.write(json.dumps(rec) + "\n")
PY
}

W="$HOME/work/UpWork"
mkdir -p "$W/client one/docs" "$HOME/loose/deep" "$W/blank"
mkrepo "$W/portfolio"
printf 'Up Work\r\n' >"$W/.kbproject"
printf '\n' >"$W/blank/.kbproject"
printf 'everything\n' >"$HOME/.kbproject"
printf 'everything\n' >/tmp/.kbproject
mkdir -p /tmp/scratchdir

N=0
session() { # <folder> [a later cwd]: a new session's transcript, and nothing left of the last
  [ "$N" = 0 ] || rm -f "$t" "$HOOKS/state/$sid".*
  N=$((N + 1))
  sid="sess-ng-$N"
  t="$HOME/.claude/projects/p$N/$sid.jsonl"
  mktx "$t" "$1" "${2:-}"
}
pins() { # <folder> <project> <how> <label>: what the capture hook makes of it
  before=$(log_count ' (ok|partial) bytes=')
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$t" "$1" "$sid" PreCompact)"
  wait_firing "$before" 60 || fail "$4: the capture never finished"
  assert_eq "$2	$3" "$(cat "$HOOKS/state/$sid.project")" "$4: the capture hook pins $2 ($3)"
  assert_eq "$2" "$(stub_field ".session_uri==\"session:$sid\"" '.project' | sort -u)" "$4: the KB was told $2"
  stub_reset
}
says() { # <folder> <project> <how> <label> [a later cwd]: all four scripts
  session "$1" "${5:-}"
  # The sweep's table first: afterwards it would only read the pin that the hook wrote.
  bash "$HOOKS/kb-flush-backfill.sh" >"$HOME/table.txt" 2>&1
  assert_eq "$2" "$(awk -v s="${sid:0:8}" 'index($2, s) == 1 { print $1; exit }' "$HOME/table.txt")" "$4: the sweep's table"
  pins "$1" "$2" "$3" "$4"
  cfg_mcp # the header of the MCP brief names the project, whatever the search finds
  fire "$HOOKS/kb-session-brief.sh" "$(start_event startup "$1")"
  cfg_rest "$RIG_TOKEN" "$LOCAL_STUB"
  assert_contains "$OUT" "[KB pre-brief · project $2]" "$4: the brief"
  if [ -d "$1" ]; then # nobody can run a command in a folder that is gone
    said=$(cd "$1" && bash "$HOOKS/kb-mail.sh" whoami 2>&1)
    assert_contains "$said" "for project '$2'" "$4: kb-mail.sh"
  fi
}

step "the folder itself, and a later record inside a repository"
says "$W" up-work kbproject "the folder" "$W/portfolio"
step "a folder below it"
says "$W/client one/docs" up-work kbproject "a folder below"
step "an empty .kbproject is passed over"
says "$W/blank" up-work kbproject "an empty file"
step "a repository in it keeps its own name"
says "$W/portfolio" portfolio gitfirst "a repository"
step "git cannot answer, or the folder is gone: never the tree above"
mkdir -p "$HOME/nogit" "$W/portfolio/src"
printf '#!/bin/sh\necho "fatal: detected dubious ownership in repository" >&2\nexit 128\n' >"$HOME/nogit/git"
chmod +x "$HOME/nogit/git"
PATH="$HOME/nogit:$PATH" says "$W/portfolio" portfolio firing "git refuses"
PATH="$HOME/nogit:$PATH" says "$W/portfolio/src" src firing "git refuses, below"
printf 'Port Folio\n' >"$W/portfolio/.kbproject"
PATH="$HOME/nogit:$PATH" says "$W/portfolio/src" port-folio kbproject "git refuses, but the repository names itself"
says "$W/portfolio/src" port-folio kbproject "control: git answers"
rm -f "$W/portfolio/.kbproject"
says "$W/gone-repo" gone-repo firing "a folder that is gone"
session "$W/gone-repo" "$W/portfolio" # the table and the brief know the first folder only
pins "$W/gone-repo" portfolio gitfirst "gone, then a live repository"

step "a first line without a letter or digit is as good as none"
for odd in '   ' '###' $'\t' 'پروجیکٹ'; do
  printf '%s\n' "$odd" >"$W/blank/.kbproject"
  says "$W/blank" up-work kbproject "only '$odd'"
done
printf '###\n' >"$W/portfolio/.kbproject"
says "$W/portfolio" portfolio gitfirst "the same in a repository"
rm -f "$W/portfolio/.kbproject"

step "a .kbproject in \$HOME, /tmp or \$TMPDIR itself names nothing"
says "$HOME/loose/deep" deep firing "below \$HOME"
says /tmp/scratchdir scratchdir firing "below /tmp"
REAL_HOME="$HOME"
HOME="$REAL_HOME//" says "$REAL_HOME/loose/deep" deep firing "a home with slashes behind it"
rm -f /tmp/.kbproject
mkdir -p "$W/temp/job"
ln -s "$W/temp" "$HOME/templink"
printf 'everything\n' >"$W/temp/.kbproject"
TMPDIR="$HOME/templink" says "$W/temp/job" job firing "a temp folder that is reached through a link"
says "$W/temp/job" everything kbproject "control: it is no temp folder"

finish
