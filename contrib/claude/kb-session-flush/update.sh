#!/usr/bin/env bash
# update.sh -- bring the KB hook scripts of this machine up to date.
#
#   ~/.claude/hooks/update.sh             # get the newest scripts, check, try and install them
#   ~/.claude/hooks/update.sh --dry-run   # get, check and try them; install nothing
#   ~/.claude/hooks/update.sh --auto      # what every starting session runs; it looks once a day
#   ~/.claude/hooks/update.sh --trust     # what install.sh runs: learn the KB's public key
#
# WHAT IS TAKEN. The KB server signs every release of these scripts (kbcore.hook_release) with a
# key that never leaves it. install.sh learns the public half once, into
# ~/.claude/kb-trust/allowed_signers. From then on this script takes only what that key has
# signed, and nothing that is older than what is installed, so nothing on the way (a container,
# the tunnel, the network) can slip something in. Without that file, on a first update or with a
# KB that signs nothing, it takes what the KB serves now, checked against the KB's own digests.
#
# --auto installs a release a week after it was made (KB_HOOK_UPDATE_DAYS), or at once when it is
# marked as stable. KB_HOOK_AUTO_UPDATE=0 turns it off. Both go into ~/.claude/kb-flush.env. What
# went wrong stands in ~/.claude/hooks/state/.update, for the next attended session to say, and
# ~/.claude/kb-setup/update.log has the rest.
#
# WHY IT DOES NOT BREAK A MACHINE. Everything is fetched and checked before anything is touched.
# Then the new scripts have to work in an empty home folder (kb-selftest.sh). The installed ones
# are kept until the new ones are in place and are what was released. If they are not, or if
# this run was cut off in between, the old ones are put back. A release whose installation failed
# here, or that failed in the empty home folder twice in a row, is not tried again, except by hand.
#
# CREDENTIALS. KB_REST_URL and a bearer come from ~/.claude/kb-flush.env (the environment
# overrides it). Any live credential may fetch the scripts, so the shared KB_TOKEN is tried first
# and then the machine's project tokens in ~/.claude/kb-tokens.env, until the KB accepts one, four
# at most: a single dead token (revoked, re-issued, a master token away from the server) must not
# keep a machine on old hooks for good. The bearer reaches curl on STDIN (`-K -`), never in argv,
# and `ipv4` pins the address family, both as in the hooks. A variable is named here, its value
# never.
set -uo pipefail

# Git Bash that is started without a login has the PATH of Windows, whose sort, find and tr are
# other programs (as in kb-hook-dispatch.sh).
case "${OSTYPE:-}" in msys* | cygwin*)
  for _dir in /usr/bin /mingw64/bin; do [ -d "$_dir" ] && PATH="$_dir:$PATH"; done
  export PATH
  ;;
esac

MODE=hand
for a in "$@"; do
  case "$a" in
    --dry-run) MODE=dry-run ;;
    --auto) MODE=auto ;;
    --trust) MODE=trust ;;
    -h | --help)
      sed -n '2,7p' "$0"
      exit 0
      ;;
    *)
      echo "update.sh: unknown argument: $a (try --dry-run)" >&2
      exit 2
      ;;
  esac
done

# The environment beats the config file, so one run can be pointed elsewhere.
# The sweep switches too: install.sh reads KB_SWEEP_INTERVAL / KB_SWEEP_TIMER
# from its environment FIRST and only then greps kb-flush.env, so a file line
# sourced here must not reach it as if it were the caller's -- a file
# `KB_SWEEP_INTERVAL=0` would otherwise overwrite an exported 1800 (the caller's
# variable is exported, so the assignment is too), and a file `export ...=0`
# would arrive unlabelled. Both are unset after the source and only the
# caller's own values re-exported; install.sh reads the file itself.
_ENV_URL="${KB_REST_URL:-}"
_ENV_TOKEN="${KB_TOKEN:-}"
_ENV_SWI="${KB_SWEEP_INTERVAL:-}"
_ENV_SWT="${KB_SWEEP_TIMER:-}"
CFG="$HOME/.claude/kb-flush.env"
if [ -f "$CFG" ]; then
  # shellcheck disable=SC1090
  . "$CFG"
fi
[ -n "$_ENV_URL" ] && KB_REST_URL="$_ENV_URL"
[ -n "$_ENV_TOKEN" ] && KB_TOKEN="$_ENV_TOKEN"
# A file that was written on Windows leaves a CR at the end of each value.
CR=$'\r'
plain() { printf '%s' "${1%"$CR"}"; }
KB_REST_URL=$(plain "${KB_REST_URL:-}")
KB_TOKEN=$(plain "${KB_TOKEN:-}")
KB_HOOK_AUTO_UPDATE=$(plain "${KB_HOOK_AUTO_UPDATE:-1}")
KB_HOOK_UPDATE_DAYS=$(plain "${KB_HOOK_UPDATE_DAYS:-7}")
unset KB_SWEEP_INTERVAL KB_SWEEP_TIMER
[ -z "$_ENV_SWI" ] || export KB_SWEEP_INTERVAL="$_ENV_SWI"
[ -z "$_ENV_SWT" ] || export KB_SWEEP_TIMER="$_ENV_SWT"
BASE="${KB_REST_URL%/}"

HOOKS="$HOME/.claude/hooks"
SETUP="$HOME/.claude/kb-setup" # where the scripts arrive, before they are installed
OLD="$SETUP/previous"          # there = an installation has begun and has not ended
STATE="$HOOKS/state/.update"
PIN="$HOME/.claude/kb-trust/allowed_signers"
PINNED=0
[ ! -e "$PIN" ] || PINNED=1
SIGNER='kb-hooks namespaces="kb-hook-release-v1" ssh-ed25519 '
NOW=$(date +%s)
LF=$'\n'

number() { case "${1:-}" in '' | *[!0-9]*) echo 0 ;; *) echo "$((10#$1))" ;; esac }
known() { sed -n "s/^$1=//p" "$STATE" 2>/dev/null | head -n 1; }
day() { date -u -d "@$1" +%Y-%m-%d 2>/dev/null || date -u -r "$1" +%Y-%m-%d 2>/dev/null || echo "$1"; }
remember() { # <checked> <ok|failed|refused|no-signer> <the release that does not work here> <why>
  TOLD=1
  mkdir -p "$HOOKS/state" &&
    printf 'checked=%s\nresult=%s\nbad=%s\nwhy=%s\n' "$1" "$2" "$3" "$4" >"$STATE.new" &&
    mv -f "$STATE.new" "$STATE"
}

if [ "$MODE" = auto ]; then
  if [ "$KB_HOOK_AUTO_UPDATE" = 0 ] || [ ! -s "$PIN" ] || [ -z "$BASE" ]; then exit 0; fi
  _ago=$((NOW - $(number "$(known checked)")))
  if [ ! -d "$OLD" ] && [ "$_ago" -ge 0 ] && [ "$_ago" -lt 72000 ]; then exit 0; fi # 20 hours
fi

if [ -z "$BASE" ]; then
  echo "update.sh: KB_REST_URL is not set (in $CFG or the environment)." >&2
  echo "           Updates fetch from the REST base, e.g. KB_REST_URL=https://api.<host>" >&2
  exit 2
fi

# "NAME VALUE" lines, in the order to try them. Of a name the LAST line counts, as for
# the hooks, which run the file; and the newest line comes first, because a new token is
# appended, so the old ones are the likely dead ones. Four at most: the KB raises an alarm
# when it had to refuse 20 requests in 10 minutes, from all machines together. The last of
# the four is the oldest name, which may well be the machine's main project.
TOKENS="$HOME/.claude/kb-tokens.env"
MOST=4
[ -z "$KB_TOKEN" ] || MOST=3
CANDIDATES=$(
  [ -z "$KB_TOKEN" ] || printf 'KB_TOKEN %s\n' "$KB_TOKEN"
  [ ! -f "$TOKENS" ] || tr -d '\r' <"$TOKENS" |
    sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}\(KB_TOKEN_[A-Z0-9_]*\)=[\"']\{0,1\}\([^\"'[:space:]]\{1,\}\).*/\2 \3/p" |
    awk -v most="$MOST" '
      { line[NR] = $0; name[NR] = $1 }
      END {
        for (i = NR; i > 0; i--) if (!seen[name[i]]++) { if (++n < most) print line[i]; else oldest = line[i] }
        if (oldest != "") print oldest
      }'
)
if [ -z "$CANDIDATES" ]; then
  echo "update.sh: no bearer found (KB_TOKEN in $CFG, or a KB_TOKEN_<PROJECT> line in $TOKENS)." >&2
  exit 2
fi

# ------------------------------------------------------------------ one run at a time
# The shell itself makes the lock (noclobber): the mkdir of the newest Ubuntu versions lets two
# racers in. It names the run and its computer, because a container may share this home folder and
# knows nothing of the processes outside. A run renews its lock while it works (bounded). A lock
# whose maker is gone, or that nobody renewed for an hour, was left by a run that died.
# --trust runs inside the installer, and changes nothing that the others touch.
LOCK="$SETUP/.update.lock"
ME="$$ ${HOSTNAME:-here}"
STAGE=""
TOLD=""
mkdir -p "$SETUP" 2>/dev/null
# Where nothing can be written there is no lock either, and that must not look like another run.
if [ "$MODE" != trust ] && ! (: >"$LOCK.$$") 2>/dev/null; then
  WHY="the folder ~/.claude/kb-setup cannot be written, so the KB hook scripts of this machine stay as they are. It must belong to you; after an installation with sudo it may belong to root."
  [ "$MODE" = auto ] || echo "update.sh: $WHY" >&2
  [ "$MODE" != auto ] || remember "$NOW" failed "$(known bad)" "$WHY" 2>/dev/null
  exit 1
fi
rm -f "$LOCK.$$"
take_lock() { (set -C && echo "$ME" >"$LOCK") 2>/dev/null; }
maker() { # -> MAKER, without a program: one that does not start must not look like a lost lock
  MAKER=""
  { read -r MAKER <"$LOCK"; } 2>/dev/null
}
mine() { maker && [ "$MAKER" = "$ME" ]; }
stale() { [ -n "$(find "$1" -mmin +60 2>/dev/null)" ]; }
busy() { # does another run go on? A lock that is empty or missing is just being made or removed
  if maker && [ "${MAKER#* }" = "${ME#* }" ] && ! kill -0 "${MAKER%% *}" 2>/dev/null; then
    return 1
  fi
  # After this computer slept, the lock of a run that goes on looks old until that run renews it.
  ! stale "$LOCK" || { sleep 5 && ! stale "$LOCK"; }
}
take_over() { # one at a time, who looks once more, and with a rename: there is a lock at any time
  ! stale "$LOCK.over" || rm -f "$LOCK.over"
  (set -C && : >"$LOCK.over") 2>/dev/null || return 1
  busy || { echo "$ME" >"$LOCK.$$" && mv -f "$LOCK.$$" "$LOCK"; }
  rm -f "$LOCK.over"
  mine
}
ours() { # nothing may be changed here any more once another run has taken over
  mine && return
  TOLD=1
  echo "update.sh: this took so long that another update has taken over. It goes on instead." >&2
  exit 1
}
if [ "$MODE" = trust ]; then
  LOCK=""
elif ! take_lock && { busy || ! take_over; }; then
  [ "$MODE" = auto ] && exit 0
  echo "update.sh: another update is running here. Nothing changed." >&2
  exit 1
fi
# --auto leaves the words to the next attended session, even after a full disk.
give_up() { # <failed|refused|no-signer> <the release that does not work here> <what happened>
  echo "update.sh: $3" >&2
  remember "$NOW" "$1" "$2" "$(printf '%s' "$3" | LC_ALL=C tr -cd '\040-\176' | cut -c1-500)"
  [ "$MODE" != auto ] || cp "$STAGE/.log" "$SETUP/update.log"
  exit 1
}
clean_up() {
  [ "$MODE$TOLD" != auto ] || [ -z "$STAGE" ] ||
    (give_up failed "$(known bad)" "an update of the KB hook scripts stopped half-way: $(tail -n 1 "$STAGE/.log")")
  rm -rf ${STAGE:+"$STAGE"}
  [ -z "$LOCK" ] || ! mine || rm -f "$LOCK"
}
trap clean_up EXIT
if [ "$MODE" != trust ]; then
  LC_ALL=C find "$SETUP" -maxdepth 1 -type d -name '.update.??????' ! -name '.update.*[!a-zA-Z0-9]*' \
    -mmin +1440 -exec rm -rf {} + 2>/dev/null
fi
STAGE=$(mktemp -d "$SETUP/.update.XXXXXX") || exit 1
[ "$MODE" != auto ] || exec >"$STAGE/.log" 2>&1

later() { # <what happened>: the KB is not there. Again in an hour
  echo "update.sh: $1" >&2
  [ "$MODE" != auto ] || remember "$((NOW - 68400))" "$(known result)" "$(known bad)" "$(known why)"
  exit 1
}

put_back() { # the scripts as they were before an installation that did not end well
  while read -r NAME; do
    if [ -s "$OLD/$NAME" ]; then
      cp -p "$OLD/$NAME" "$HOOKS/.old.$$" && mv -f "$HOOKS/.old.$$" "$HOOKS/$NAME" || return 1
    elif [ -e "$OLD/$NAME" ]; then # the power failed before this copy was on the disk
      echo "update.sh: the copy of $NAME is empty, so the installed one stays"
    elif [ -f "$HOOKS/$NAME" ]; then # it came with that installation
      mv -f "$HOOKS/$NAME" "$STAGE/" || return 1
    fi
  done <"$OLD/names"
  drop_old
}
# With one rename: half a copy that is still there would count as "these scripts are new".
drop_old() { mv "$OLD" "$STAGE/.dropped"; }
if [ "$MODE" != trust ] && [ -d "$OLD" ]; then
  put_back || give_up failed "$(known bad)" "an update was cut off on this machine, and the KB hook scripts from before it could not be put back into $HOOKS. They are in $OLD."
  echo "update.sh: an update was cut off here. The scripts are again as they were before it."
fi

# ---------------------------------------------------------------- asking the KB
fetch() { # <path> <file> -> CODE
  CODE=$(printf 'ipv4\nheader = "Authorization: Bearer %s"\n' "$KB_TOKEN" |
    curl -sS -K - --max-time 60 --max-filesize 5000000 -o "$2" -w '%{http_code}' "$BASE$1" 2>/dev/null) || CODE=000
}
ask() { # <path> <file> -> CODE 200 or 404; the credential that the KB accepts stays in KB_TOKEN
  CODE=000
  REFUSED=""
  while read -r NAME KB_TOKEN; do
    fetch "$1" "$2"
    [ "$CODE" = 401 ] || break # not reached, or a KB in trouble: another token changes nothing
    REFUSED="$REFUSED${REFUSED:+, }$NAME"
  done < <(printf '%s\n' "$CANDIDATES")
  case "$CODE" in
    200 | 404) echo "update.sh: the KB accepted $NAME${REFUSED:+ (it refused $REFUSED)}" ;;
    401)
      WHY="the KB refused every credential tried here: $REFUSED. Nothing changed."
      HOW="It needs a new token: kb_setup(project=\"...\") in a session that is connected to the KB prints one block to run here."
      # Waiting brings no new token, so the next attended session has to say it.
      [ "$MODE" != auto ] || give_up failed "$(known bad)" "an update of the KB hook scripts stopped: $WHY $HOW"
      later "$WHY$LF           $HOW"
      ;;
    *) later "could not fetch $BASE$1 (HTTP $CODE; 000 = not reached). Nothing changed." ;;
  esac
}

kb_sha256() { # <file> -> lowercase hex digest; empty when this box has no backend
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" 2>/dev/null | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1
  else
    for _py in python3 python; do
      if command -v "$_py" >/dev/null 2>&1; then
        "$_py" -c 'import hashlib,sys
print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1" 2>/dev/null
        return
      fi
    done
  fi
}
have_sha() {
  local digest
  digest=$(kb_sha256 "$0") && [ -n "$digest" ]
}

# ------------------------------------------------------------------- signatures
signed_by() { # <allowed signers> <signature> <text>
  # Some wrappers report success even when the text is wrong.
  ssh-keygen -Y verify -f "$1" -I kb-hooks -n kb-hook-release-v1 -s "$2" <"$3" >/dev/null 2>&1 &&
    ! ssh-keygen -Y verify -f "$1" -I kb-hooks -n kb-hook-release-v1 -s "$2" <<<"changed" >/dev/null 2>&1
}
NEEDS="ssh-keygen of OpenSSH 8.1 or newer, and sha256sum"
can_check() { # does a good signature count as good here? -Y came with OpenSSH 8.1
  have_sha && mkdir "$STAGE/.try" || return 1
  (
    cd "$STAGE/.try" || exit 1
    ssh-keygen -q -t ed25519 -N '' -C try -f key </dev/null &&
      printf '%s%s\n' "$SIGNER" "$(cut -d' ' -f2 key.pub)" >pin &&
      ssh-keygen -Y sign -q -f key -n kb-hook-release-v1 <pin >sig &&
      signed_by pin sig pin
  ) >/dev/null 2>&1
}

if [ "$MODE" = trust ]; then
  AUTO="by themselves, a week after a release (KB_HOOK_AUTO_UPDATE=0 in $CFG turns that off)"
  [ "$KB_HOOK_AUTO_UPDATE" != 0 ] || AUTO="by hand ($HOOKS/update.sh): KB_HOOK_AUTO_UPDATE=0"
  BYHAND="by hand ($HOOKS/update.sh)"
  if [ ! -s "$PIN" ] && ! can_check; then
    echo "updates:  $BYHAND: signatures cannot be checked here (that takes $NEEDS)"
    exit 0
  fi
  CODE=$(ask /api/setup/signer "$STAGE/signer" >/dev/null 2>&1 && echo "$CODE")
  if [ -s "$PIN" ]; then
    [ "$CODE" != 200 ] || cmp -s "$STAGE/signer" "$PIN" ||
      AUTO="REFUSED: this KB signs with another key than the one that this machine knows. If that is right, delete ${PIN%/*} and install again"
  elif [ "$CODE" = 404 ]; then
    AUTO="$BYHAND: this KB signs no releases"
  elif [ "$CODE" != 200 ] || [ "$(grep -c '' "$STAGE/signer")" != 1 ] ||
    ! LC_ALL=C grep -q "^${SIGNER}[A-Za-z0-9+/=]\{40,100\}\$" "$STAGE/signer"; then
    AUTO="$BYHAND: the KB did not say which key it signs with"
  else
    (umask 077 && mkdir -p "${PIN%/*}" && cat "$STAGE/signer" >"$PIN.new" && mv -f "$PIN.new" "$PIN") ||
      AUTO="$BYHAND: ${PIN%/*} could not be written"
  fi
  echo "updates:  $AUTO"
  exit 0
fi

# ------------------------------------------------------------ what there is to install
# FILES: one "<name> <sha256>" per line; FROM: where they are; RELEASED: when they were signed
RELEASED=""
INSTALLED=$(number "$(cat "$HOOKS/.setup-release" 2>/dev/null)")
[ "$INSTALLED" -le "$NOW" ] || INSTALLED=0 # written while the clock was wrong
# The newest signed release that was ever here. Its number is the KB's, so no clock of this
# machine, wrong or right, makes room for an older one.
NEWEST="${PIN%/*}/newest"
FLOOR=$(number "$(cat "$NEWEST" 2>/dev/null)")
save_release() {
  [ -n "$RELEASED" ] && [ "$RELEASED" -gt "$FLOOR" ] || return 0
  if printf '%s\n' "$RELEASED" >"$NEWEST.new"; then
    sync -d "$NEWEST.new" 2>/dev/null || sync "$NEWEST.new" 2>/dev/null || true
    [ ! -d "$NEWEST" ] && mv -f "$NEWEST.new" "$NEWEST" && return 0
  fi
  give_up failed "$(known bad)" "The update is not finished. Could not save the release number in $NEWEST."
}
if [ "$MODE" = auto ] || [ "$PINNED" = 1 ] || [ -e "$PIN" ]; then
  [ -s "$PIN" ] || give_up refused "$(known bad)" "The KB's signing key is missing. Nothing changed."
  DAYS=0
  if [ "$MODE" = auto ]; then
    case "$KB_HOOK_UPDATE_DAYS" in '' | *[!0-9]*) DAYS=7 ;; *) DAYS=$(number "$KB_HOOK_UPDATE_DAYS") ;; esac
    [ "$DAYS" -le 365 ] || DAYS=365
  fi
  ask "/api/setup/release?days=$DAYS" "$STAGE/.release"
  if [ "$CODE" = 404 ]; then
    [ "$MODE" = auto ] && remember "$NOW" ok "" "" && exit 0
    echo "update.sh: the KB offers no signed release, and this machine takes nothing else. Nothing changed." >&2
    echo "           To take what the KB serves, and learn its key anew: delete ${PIN%/*} and run this again." >&2
    exit 1
  fi
  sed '/^-----BEGIN SSH SIGNATURE-----$/,$d' "$STAGE/.release" >"$STAGE/.list"
  sed -n '/^-----BEGIN SSH SIGNATURE-----$/,$p' "$STAGE/.release" >"$STAGE/.sig"
  # The signature covers the digests, so without a program for those it covers nothing.
  if ! have_sha || ! signed_by "$PIN" "$STAGE/.sig" "$STAGE/.list"; then
    can_check || give_up no-signer "$(known bad)" "this machine can no longer check signatures (that takes $NEEDS), so its KB hook scripts stay as they are."
    give_up refused "$(known bad)" "REFUSED an update of the KB hook scripts: it is not signed with the key that this machine knows ($PIN). The installed scripts stay. If this machine was moved to another KB, delete ${PIN%/*} and run ~/.claude/hooks/update.sh. If not, somebody may be tampering with the KB."
  fi
  # Exactly what kbcore.hook_release writes, or nothing at all: "released version stable", then
  # the FILES
  PARSED=$(LC_ALL=C awk '
    function hex(s, n) { return length(s) == n && s !~ /[^0-9a-f]/ }
    $0 != ($1 " " $2 (NF == 3 ? " " $3 : "")) { odd = 1 }
    NR == 1 { if ($0 != "kb-hook-release 1") odd = 1; next }
    NR == 2 { if ($1 != "released" || NF != 2 || length($2) != 10 || $2 !~ /^[1-9][0-9]*$/) odd = 1 }
    NR == 3 { if ($1 != "version" || NF != 2 || !hex($2, 12)) odd = 1 }
    NR == 4 { if ($1 != "stable" || NF != 2 || ($2 != "yes" && $2 != "no")) odd = 1 }
    NR < 5 { head = head $2 " "; next }
    { if ($1 != "file" || NF != 3 || !hex($2, 64) || $3 !~ /^[a-z][a-z0-9-]*\.sh$/ || seen[$3]++) odd = 1
      files = files "\n" $3 " " $2 }
    END { if (!odd && seen["install.sh"] && seen["kb-selftest.sh"]) print head files }
  ' "$STAGE/.list")
  [ -n "$PARSED" ] || give_up refused "$(known bad)" "REFUSED an update of the KB hook scripts: it is signed, but it does not read like one. The installed scripts stay."
  read -r RELEASED VERSION STABLE <<<"${PARSED%%"$LF"*}"
  FILES=${PARSED#*"$LF"}
  FROM="/api/setup/release/$RELEASED"
  HERE=$(cat "$HOOKS/.setup-version" 2>/dev/null)
  if [ "$MODE" = auto ]; then
    if [ "$VERSION" = "$HERE" ]; then # by whatever way, also after it had failed here once
      save_release
      remember "$NOW" ok "" ""
      exit 0
    fi
    if [ "$RELEASED" = "$(known bad)" ]; then # it stands there why
      remember "$NOW" "$(known result)" "$RELEASED" "$(known why)"
      exit 0
    fi
    # A cut after save_release can put the old scripts back. The very same release may finish.
    if [ "$RELEASED" -le "$INSTALLED" ] || [ "$RELEASED" -lt "$FLOOR" ] ||
      { [ "$STABLE" = no ] && [ "$((RELEASED + DAYS * 86400))" -gt "$NOW" ]; }; then
      remember "$NOW" ok "" ""
      exit 0
    fi
  elif [ "$VERSION" != "$HERE" ] && { [ "$RELEASED" -lt "$INSTALLED" ] || [ "$RELEASED" -lt "$FLOOR" ]; }; then
    echo "update.sh: the newest release is of $(day "$RELEASED"), and what is installed here is newer. Nothing changed."
    exit 0
  fi
  echo "update.sh: signed release of $(day "$RELEASED"), version $VERSION"
else
  # {"version":"<12 hex>","files":{"<name>":"<sha256>",...},"count":N}. The name pattern is the
  # allowlist: a plain file name with a 64-hex digest. Nothing else is a file to fetch, so
  # nothing can steer a write out of the staging folder.
  ask /api/setup/manifest.json "$STAGE/.served"
  MANIFEST=$(tr -d ' \n\r\t' <"$STAGE/.served")
  VERSION=$(printf '%s' "$MANIFEST" | sed -n 's/.*"version":"\([a-f0-9]*\)".*/\1/p')
  FILES=$(printf '%s' "$MANIFEST" | sed -n 's/.*"files":{\([^}]*\)}.*/\1/p' |
    tr ',' '\n' | sed -n 's/^"\([A-Za-z0-9_-][A-Za-z0-9_.-]*\)":"\([a-f0-9]\{64\}\)"$/\1 \2/p')
  FROM=/api/setup
  if [ -z "$VERSION" ] || [ -z "$FILES" ]; then
    echo "update.sh: the manifest listed no fetchable files. Nothing changed." >&2
    exit 1
  fi
fi

# ------------------------------------------------------------- fetch, check, try
HAVE_SHA=1
[ -n "$RELEASED" ] || have_sha || HAVE_SHA=0
[ "$HAVE_SHA" = 1 ] || echo "update.sh: no sha256 backend on this box -- downloads are NOT verified here (install.sh will report the same)" >&2
N=0
while read -r NAME WANT; do
  fetch "$FROM/$NAME" "$STAGE/$NAME"
  [ "$CODE" = 200 ] || later "fetch FAILED for $NAME (HTTP $CODE) -- aborting, nothing changed."
  GOT=$(kb_sha256 "$STAGE/$NAME") || GOT=""
  if [ "$HAVE_SHA" = 1 ] && [ "$GOT" != "$WANT" ]; then
    [ -z "$RELEASED" ] || give_up refused "$(known bad)" "REFUSED an update of the KB hook scripts: its $NAME is not the file that was signed. The installed scripts stay. Somebody may be tampering with the KB."
    echo "update.sh: sha256 MISMATCH for $NAME (expected $(printf '%.12s' "$WANT"), got $(printf '%.12s' "$GOT")) -- aborting, nothing changed." >&2
    exit 1
  fi
  chmod 0755 "$STAGE/$NAME"
  N=$((N + 1))
done <<<"$FILES"
echo "update.sh: fetched and verified $N file(s) (version $VERSION)"
if [ ! -f "$STAGE/install.sh" ]; then
  echo "update.sh: the server did not serve install.sh -- cannot install. Nothing changed." >&2
  exit 1
fi

bounded() { # <seconds> command... -> its exit code, or 124 when it did not end in time
  _left=$1
  shift
  "$@" </dev/null &
  _pid=$!
  while kill -0 "$_pid" 2>/dev/null; do
    if [ "$_left" -le 0 ] || ! mine; then
      kill "$_pid" 2>/dev/null
      wait "$_pid" 2>/dev/null
      ours
      return 124
    fi
    touch "$LOCK"
    sleep 1
    _left=$((_left - 1))
  done
  wait "$_pid"
}
WHAT="The KB hook scripts${RELEASED:+ of $(day "$RELEASED")} (version $VERSION)"
if [ -f "$STAGE/kb-selftest.sh" ]; then # a KB from before it serves none
  echo "update.sh: trying them in an empty home folder, which takes some seconds"
  # Not in /tmp: where that is mounted noexec, no program of the test would start. And with the
  # jq of this machine, which may lie beside the hooks or be named in the config only.
  bounded 600 env TMPDIR="$STAGE" PATH="$HOOKS:$PATH" ${KB_JQ:+KB_JQ="$KB_JQ"} \
    "${BASH:-bash}" "$STAGE/kb-selftest.sh" >"$STAGE/.said" 2>&1
  RC=$?
  cat "$STAGE/.said"
  if [ "$RC" != 0 ]; then
    WHY="$WHAT do not work on this machine, so the installed ones stay."
    BAD=$(known bad) # a full disk, say: tried once more the next day, and the second time counts
    case "$(known why)" in "$WHY"*) BAD=$RELEASED ;; esac
    give_up failed "$BAD" "$WHY $(tail -n 1 "$STAGE/.said")"
  fi
fi

# What was just written may be empty after a power cut. With -d these files are written through and
# nothing else; without it the sync of the newest Ubuntu versions takes the whole computer. Where
# -d does not work, plain sync does. It is a precaution: an update goes on when it fails.
to_disk() { # <folder>
  bounded 60 find "$1/" -maxdepth 1 -type f -exec sh -c 'sync -d "$@" || sync "$@"' sh {} + 2>/dev/null
}
keep_set() { # what is installed now also lies in ~/.claude/kb-setup
  while read -r NAME _; do mv -f "$STAGE/$NAME" "$SETUP/$NAME" || return 1; done <<<"$FILES"
}
if [ "$MODE" = dry-run ]; then
  keep_set || exit 1
  echo "update.sh: --dry-run -- they are in $SETUP. install.sh NOT run; ~/.claude/hooks is unchanged."
  exit 0
fi

# ------------------------------------------------------------------------- install
# install.sh owns ~/.claude/hooks: it puts each file there with a rename, compares it with the
# digests given here, and writes .setup-version only when all of them are right.
{
  printf '{"version":"%s","files":{' "$VERSION"
  printf '%s\n' "$FILES" | awk '{ printf "%s\"%s\":\"%s\"", (NR > 1 ? "," : ""), $1, $2 }'
  printf '}}\n'
} >"$STAGE/.manifest"
KEEP="$STAGE/.previous"
mkdir "$KEEP" && printf '%s\n' "$FILES" .setup-version .setup-release | cut -d' ' -f1 >"$KEEP/names" || exit 1
while read -r NAME; do
  [ ! -f "$HOOKS/$NAME" ] || cp -p "$HOOKS/$NAME" "$KEEP/$NAME" || exit 1
done <"$KEEP/names"
to_disk "$KEEP"
ours
mv "$KEEP" "$OLD" || exit 1

# The bearer is the installer's FETCH credential; it never writes it into a config file. A code
# that the setup block left in this shell is of no use to an update.
unset KB_ENROL_CODE
export KB_REST_URL="$BASE" KB_SETUP_BEARER="$KB_TOKEN" KB_SETUP_MANIFEST_FILE="$STAGE/.manifest" KB_SETUP_RELEASED="$RELEASED"
bounded 300 "${BASH:-bash}" "$STAGE/install.sh"
RC=$?
ours
if [ "$RC" != 0 ] || [ "$(cat "$HOOKS/.setup-version" 2>/dev/null)" != "$VERSION" ]; then
  put_back || give_up failed "$RELEASED" "$WHAT could not be installed (install.sh ended with $RC), and the ones from before could not be put back into $HOOKS. They are in $OLD."
  give_up failed "$RELEASED" "$WHAT could not be installed on this machine (install.sh ended with $RC), so the ones from before are back."
fi
to_disk "$HOOKS"
save_release
drop_old || exit 1
keep_set
remember "$NOW" ok "" ""
echo "update.sh: done. The KB hook scripts of this machine are version $VERSION."
[ "$MODE" != auto ] || cp "$STAGE/.log" "$SETUP/update.log"
exit 0
