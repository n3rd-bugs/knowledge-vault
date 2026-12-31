#!/usr/bin/env bash
# CASE: a finished sweep holds the hooks' next one back for KB_SWEEP_INTERVAL.
# PINS (flush-session-to-kb.sh kb_sweep_trigger with the REAL kb-flush-backfill.sh --auto):
#   * a run deletes .sweep.trigger, the stamp that limits it. Case 31 counts runs with a
#     stand-in that never deletes it, case 33 pins the deletion alone, so nothing saw that
#     the two together walked every transcript again at every turn.
#   * a closed Stop starts one run; the closed Stops after it start none;
#   * once .sweep-last is older than the interval, the next Stop starts one again;
#   * a .sweep-last from the future (a clock that was wrong once) does not hold it back;
#   * while no run comes, .sweep.trigger keeps the time of the first request.
. /rig/lib.sh

new_home onesweep
stub_reset
cfg_rest
install_hooks >/dev/null
ST="$HOOKS/state"
mkdir -p "$ST" "$HOME/.claude/projects/-turns"
T="$HOME/.claude/projects/-turns/s-turns.jsonl"
mk_transcript "$T" 5

# The installed sweep behind a counter of its starts.
mv "$HOOKS/kb-flush-backfill.sh" "$HOOKS/real-sweep.sh"
cat >"$HOOKS/kb-flush-backfill.sh" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >>"$HOME/sweeps" # it understands --auto
exec bash "$HOOKS/real-sweep.sh" "\$@"
EOF
chmod +x "$HOOKS/kb-flush-backfill.sh"
: >"$HOME/sweeps"
turn() { # <sweeps expected in all> <label>
  local i=0
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$T" "$HOME/work" s-turns Stop)"
  assert_eq "0" "$RC" "$2: the hook exits 0"
  settle
  while [ -e "$ST/.sweep.trigger" ] && [ "$i" -lt 80 ]; do
    i=$((i + 1))
    sleep 0.25
  done
  assert_eq "$1" "$(wc -l <"$HOME/sweeps" | tr -d ' ')" "$2: $1 sweep(s) in all"
}

step "the first closed Stop starts a run, and the run deletes its trigger"
turn 1 "turn 1"
assert_file_missing "$ST/.sweep.trigger" "the finished run deleted .sweep.trigger"
if [ -s "$ST/.sweep-last" ]; then pass "and wrote .sweep-last"; else fail "no .sweep-last"; fi
assert_eq "--auto" "$(cat "$HOME/sweeps")" "it was an --auto run"

step "the turns after it start none"
turn 1 "turn 2"
turn 1 "turn 3"

step "an old record lets the next one start, and so does one from the future"
touch -d '31 minutes ago' "$ST/.sweep-last"
turn 2 "after the interval"
turn 2 "right after that"
touch -d 'tomorrow' "$ST/.sweep-last"
turn 3 "a record from tomorrow"

step "a request that nobody answers keeps the time of the first one, for the push"
printf '#!/usr/bin/env bash\nexit 3 # --auto, but another run holds the lock\n' >"$HOOKS/kb-flush-backfill.sh"
touch -d '31 minutes ago' "$ST/.sweep-last"
A=$(date +%s)
fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$T" "$HOME/work" s-turns Stop)"
FIRST=$(cat "$ST/.sweep.trigger")
assert_ge "$FIRST" "$A" "the first request writes its time"
printf '%s' "$((FIRST - 4000))" >"$ST/.sweep.trigger"
touch -d '31 minutes ago' "$ST/.sweep.trigger"
fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$T" "$HOME/work" s-turns Stop)"
assert_eq "$((FIRST - 4000))" "$(cat "$ST/.sweep.trigger")" "the next one leaves it"
if [ -n "$(find "$ST/.sweep.trigger" -mmin -5)" ]; then pass "and the file is new again"; else fail "the second Stop asked for no run"; fi

finish
