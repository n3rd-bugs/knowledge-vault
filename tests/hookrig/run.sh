#!/usr/bin/env bash
# Hermetic test rig for the Claude Code <-> Knowledge Vault session hooks.
#
#   bash tests/hookrig/run.sh                 # build + run every case
#   bash tests/hookrig/run.sh 05 07           # run only matching cases
#   KB_SKILL_DIR=~/.claude/skills/kb-session-flush bash tests/hookrig/run.sh
#   bash tests/hookrig/run.sh --clean         # also drop the built image(s)
#
# IMAGE VARIANTS: a case that needs a differently-equipped box declares it in its
# header with `# IMAGE: <variant>`; run.sh then builds tests/hookrig/Dockerfile.
# <variant> FROM the base image and runs that case in it. No header = the base
# image. Variants live in one place (the Dockerfile) so "what this box lacks" is
# reviewable, and a case cannot silently depend on an image nobody built.
#
# GUARANTEES (see README.md):
#   * every case runs in a FRESH container with its own HOME -- the host's
#     ~/.claude is never read or written (only the skill dir is mounted, :ro)
#   * containers sit on an --internal docker network: no route to the live KB,
#     the live Postgres, the host, or the internet. The only reachable service
#     is the stub this script starts.
#   * containers and the network are removed on exit, success or failure.
set -uo pipefail

RIG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The skill under test defaults to the REPO copy (contrib/ is canonical -- see
# Makefile sync-assets), so `make hooktest` always tests what is committed. Point
# KB_SKILL_DIR at ~/.claude/skills/kb-session-flush to test an installed copy.
REPO_SKILL="$(cd "$RIG_DIR/../.." && pwd)/contrib/claude/kb-session-flush"
SKILL_DIR="${KB_SKILL_DIR:-$REPO_SKILL}"
IMAGE="${KB_HOOKRIG_IMAGE:-kb-hookrig:1}"
# Per-run unique names. Two rigs on one host (two devs, or CI shards) MUST NOT
# collide — and worse, must not CLEAN UP each other: with fixed names one run's
# trap removed another run's stub mid-flight ("No such container: kb-hookrig-stub").
# Found by running three instances concurrently.
RUNID="$$-$(date +%s)-${RANDOM:-0}"
NET="kb-hookrig-net-$RUNID"
STUB_CT="kb-hookrig-stub-$RUNID"
BUILD_LOG="${TMPDIR:-/tmp}/kb-hookrig-build-$RUNID.log"
# Image tags are shared on purpose (deterministic from the Dockerfiles, so a
# concurrent run can reuse them), but two docker builds racing on the same tag
# thrash the builder — serialise just the build phase when flock is available.
BUILD_LOCK="${TMPDIR:-/tmp}/kb-hookrig-build.lock"
# Fake, shaped like a real bearer -- the rig must never carry a live token.
RIG_TOKEN="kbg_0000000000000000000000000000000000000000000"
CLEAN_IMAGE=0

FILTERS=()
for a in "$@"; do
  case "$a" in
    --clean) CLEAN_IMAGE=1 ;;
    -h | --help)
      sed -n '2,21p' "$0"
      exit 0
      ;;
    *) FILTERS+=("$a") ;;
  esac
done

c_red() { printf '\033[31m%s\033[0m' "$1"; }
c_grn() { printf '\033[32m%s\033[0m' "$1"; }
c_yel() { printf '\033[33m%s\033[0m' "$1"; }
die() {
  printf '%s\n' "$(c_red "ABORT: $*")" >&2
  exit 2
}

command -v docker >/dev/null || die "docker is required"
docker info >/dev/null 2>&1 || die "cannot talk to the docker daemon"
SKILL_DIR="$(cd "$SKILL_DIR" 2>/dev/null && pwd)" || die "skill dir not found: ${KB_SKILL_DIR:-$HOME/.claude/skills/kb-session-flush}"
for f in install.sh flush-session-to-kb.sh kb-session-brief.sh kb-mcp-call.sh; do
  [ -f "$SKILL_DIR/$f" ] || die "skill dir is missing $f: $SKILL_DIR"
done

# --------------------------------------------------------------- host tripwire
# The rig must not touch the host's Claude Code install. Fingerprint the files an
# accidental `install.sh` on the host would rewrite, and re-check at the end.
host_fingerprint() {
  for f in "$HOME/.claude/settings.json" "$HOME/.claude/kb-flush.env" \
    "$HOME/.claude/hooks/flush-session-to-kb.sh" "$HOME/.claude/hooks/kb-session-brief.sh"; do
    if [ -e "$f" ]; then sha256sum "$f" 2>/dev/null; else echo "absent $f"; fi
  done
}
HOST_BEFORE="$(host_fingerprint)"

# Image variants requested by case headers (`# IMAGE: nojq`), deduped.
VARIANTS=$(sed -n 's/^# IMAGE: *//p' "$RIG_DIR"/cases/*.sh 2>/dev/null | tr -d ' \r' | sort -u)
image_for() { # case-path -> the image that case runs in
  local v
  v=$(sed -n 's/^# IMAGE: *//p' "$1" | head -1 | tr -d ' \r')
  if [ -n "$v" ]; then printf '%s-%s' "$IMAGE" "$v"; else printf '%s' "$IMAGE"; fi
}

cleanup() {
  docker rm -f "$STUB_CT" >/dev/null 2>&1
  docker network rm "$NET" >/dev/null 2>&1
  rm -f "$BUILD_LOG"
  if [ "$CLEAN_IMAGE" = 1 ]; then
    for v in $VARIANTS; do docker rmi -f "$IMAGE-$v" >/dev/null 2>&1; done
    docker rmi -f "$IMAGE" >/dev/null 2>&1
  fi
  return 0
}
trap cleanup EXIT INT TERM
cleanup # a previous interrupted run leaves nothing behind

printf '\n== kb hook rig ==\n'
printf 'skill under test : %s\n' "$SKILL_DIR"
printf 'image            : %s\n' "$IMAGE"

# Serialise the build phase across concurrent rigs (no-op without flock). The braces keep
# 2>/dev/null to this line: on `exec` itself it would silence every ABORT further down.
{ exec 9>"$BUILD_LOCK"; } 2>/dev/null || true
command -v flock >/dev/null 2>&1 && flock 9 2>/dev/null || true

printf '\n-- building the test image\n'

docker build -t "$IMAGE" "$RIG_DIR" >"$BUILD_LOG" 2>&1 || {
  tail -25 "$BUILD_LOG"
  die "image build failed (full log: $BUILD_LOG)"
}
rm -f "$BUILD_LOG"
printf '   ok\n'

for v in $VARIANTS; do
  [ -f "$RIG_DIR/Dockerfile.$v" ] || die "a case asks for image variant '$v' but $RIG_DIR/Dockerfile.$v does not exist"
  printf -- '-- building the %s image variant\n' "$v"
  docker build -f "$RIG_DIR/Dockerfile.$v" --build-arg "BASE=$IMAGE" -t "$IMAGE-$v" "$RIG_DIR" \
    >"$BUILD_LOG" 2>&1 || {
    tail -25 "$BUILD_LOG"
    die "variant build failed: $v (full log: $RIG_DIR/.build.log)"
  }
  rm -f "$BUILD_LOG"
  printf '   ok (%s)\n' "$IMAGE-$v"
done

command -v flock >/dev/null 2>&1 && flock -u 9 2>/dev/null || true   # builds done; let other rigs build

printf -- '-- creating the isolated network (--internal: no egress)\n'

docker network create --internal "$NET" >/dev/null || die "could not create $NET"

printf -- '-- starting the stub KB server\n'
docker run -d --name "$STUB_CT" --network "$NET" --network-alias hookrig-stub \
  --read-only --tmpfs /tmp:rw,size=64m \
  -v "$RIG_DIR:/rig:ro" -v "$SKILL_DIR:/skill:ro" \
  -e "RIG_TOKEN=$RIG_TOKEN" -e "SKILL=/skill" \
  "$IMAGE" python3 /rig/stub_server.py >/dev/null || die "could not start the stub"

ready=0
for _ in $(seq 1 40); do
  if docker exec "$STUB_CT" curl -sf --max-time 2 http://127.0.0.1:8000/__health >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 0.25
done
[ "$ready" = 1 ] || {
  docker logs "$STUB_CT" 2>&1 | tail -20
  die "the stub never became healthy"
}
printf '   ok\n'

# ------------------------------------------------------------------- case loop
mapfile -t CASES < <(find "$RIG_DIR/cases" -name '*.sh' | sort)
[ "${#CASES[@]}" -gt 0 ] || die "no cases found"

RESULTS=()
FAILED=0
for case_path in "${CASES[@]}"; do
  name="$(basename "$case_path" .sh)"
  if [ "${#FILTERS[@]}" -gt 0 ]; then
    keep=0
    for f in "${FILTERS[@]}"; do case "$name" in *"$f"*) keep=1 ;; esac; done
    [ "$keep" = 1 ] || continue
  fi
  xfail=0
  grep -q '^# EXPECT: xfail' "$case_path" && xfail=1

  case_image="$(image_for "$case_path")"
  if [ "$case_image" = "$IMAGE" ]; then
    printf '\n== %s ==\n' "$name"
  else
    printf '\n== %s ==  [image: %s]\n' "$name" "${case_image##*:}"
  fi
  # A case that needs a /tmp where no program may start says so with `# TMP: noexec`.
  tmp=()
  ! grep -q '^# TMP: noexec' "$case_path" || tmp=(--tmpfs /tmp:rw,noexec,mode=1777)
  t0=$(date +%s)
  docker run --rm --network "$NET" "${tmp[@]}" \
    --add-host kb.example.com:127.0.0.1 \
    --add-host api.example.com:127.0.0.1 \
    --add-host web.example.com:127.0.0.1 \
    -v "$SKILL_DIR:/skill:ro" -v "$RIG_DIR:/rig:ro" \
    -e "STUB=http://hookrig-stub:8000" -e "RIG_TOKEN=$RIG_TOKEN" -e "SKILL=/skill" \
    "$case_image" bash "/rig/cases/$name.sh"
  rc=$?
  t1=$(date +%s)

  if [ "$xfail" = 1 ]; then
    if [ "$rc" -eq 0 ]; then
      status="XPASS"
      FAILED=$((FAILED + 1))
    else
      status="XFAIL"
    fi
  elif [ "$rc" -eq 0 ]; then
    status="PASS"
  else
    status="FAIL"
    FAILED=$((FAILED + 1))
  fi
  RESULTS+=("$status|$name|$((t1 - t0))s")
done
# A mistyped filter runs nothing, and nothing failed either: that must not read as a pass.
[ "${#RESULTS[@]}" -gt 0 ] || die "no case ran, none matches: ${FILTERS[*]}"

# ---------------------------------------------------------------------- report
printf '\n\n%s\n' "=========================== RESULTS ==========================="
printf '%-7s %-34s %6s   %s\n' STATUS CASE TIME PINS
printf '%s\n' "---------------------------------------------------------------"
for r in "${RESULTS[@]}"; do
  st="${r%%|*}"
  rest="${r#*|}"
  nm="${rest%%|*}"
  tm="${rest##*|}"
  pin=$(sed -n 's/^# PINS: *//p' "$RIG_DIR/cases/$nm.sh" | head -1 | cut -c1-60)
  case "$st" in
    PASS) col=$(c_grn PASS) ;;
    XFAIL) col=$(c_yel XFAIL) ;;
    XPASS) col=$(c_red XPASS) ;;
    *) col=$(c_red FAIL) ;;
  esac
  printf '%-16s %-34s %6s   %s\n' "$col" "$nm" "$tm" "$pin"
done
printf '%s\n' "---------------------------------------------------------------"

# The host must be exactly as we found it.
if [ "$HOST_BEFORE" != "$(host_fingerprint)" ]; then
  printf '%s\n' "$(c_red 'HOST TRIPWIRE: ~/.claude changed during this run -- investigate immediately')"
  FAILED=$((FAILED + 1))
else
  printf 'host ~/.claude unchanged (tripwire ok)\n'
fi

if [ "$FAILED" -eq 0 ]; then
  printf '%s\n\n' "$(c_grn "all cases green (XFAIL = a known hook defect, see the case header)")"
  exit 0
fi
printf '%s\n\n' "$(c_red "$FAILED case(s) failed")"
exit 1
