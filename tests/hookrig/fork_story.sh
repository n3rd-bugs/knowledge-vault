# shellcheck shell=bash
# The story of cases 84 and 85: what a fork of a conversation sends. Its records have the shape
# that Claude Code writes since December 2026: every copied one has a new id and `forkedFrom`, the
# bookkeeping between them does not.
ORIG=aaaa1111-0000-4000-8000-000000000001

talk() { # <file> <session> <year> <records> <word> -- the session says something (appended)
  "$RIG_PY" - "$@" "$HOME/work/acme" <<'EOF'
import json, sys, uuid
path, sid, year, n, word, cwd = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5], sys.argv[6]
line = lambda r: json.dumps(r, separators=(",", ":")) + "\n"
with open(path, "a", encoding="utf-8") as fh:
    for i in range(n):
        if i % 5 == 0:
            fh.write(line({"type": "file-history-snapshot", "messageId": word, "snapshot": {"i": i}}))
        fh.write(line({"type": "user" if i % 2 else "assistant", "uuid": str(uuid.uuid4()), "sessionId": sid,
                       "timestamp": f"{year}-01-01T00:{i // 60 % 60:02d}:{i % 60:02d}.000Z", "cwd": cwd,
                       "message": {"role": "user", "content": f"{word} {i} " + "é" * 900}}))
EOF
}
fork_of() { # <original's file> <the fork's file> <the fork's session>
  "$RIG_PY" - "$@" <<'EOF'
import json, sys, uuid
src, dst, sid = sys.argv[1:4]
with open(src, encoding="utf-8") as a, open(dst, "w", encoding="utf-8") as b:
    for raw in a:
        r = json.loads(raw)
        if "uuid" in r:
            r |= {"forkedFrom": {"sessionId": r["sessionId"], "messageUuid": r["uuid"]}, "uuid": str(uuid.uuid4()), "sessionId": sid}
        b.write(json.dumps(r, separators=(",", ":")) + "\n")
EOF
}
size() { wc -c <"$1" | tr -d ' '; }
sent() { stub_field ".session_uri==\"session:$1\"" '.transcript_bytes' | awk '{ s += $1 } END { print s + 0 }'; }
goes() { # <file> <session> -- one firing, until it is through
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$1" "$HOME/work/acme" "$2" PreCompact)"
  assert_eq "0" "$RC" "the hook exits 0"
  wait_log "flush .* ok bytes=.* sid=$(printf '%s' "$2" | cut -c1-8)\$" 60 || fail "$2 never drained: $(tail -3 "$LOGF" | tr '\n' '|')"
}

fork_story() { # <name of the box>
  new_home "fork-$1"
  stub_reset
  cfg_rest
  install_hooks >/dev/null
  ST="$HOOKS/state"
  P="$HOME/.claude/projects/-acme"
  mkdir -p "$ST" "$P" "$HOME/work/acme"
  export KB_SWEEP_INTERVAL=0
  printf '2050-01-01T00:00:00Z\n' >"$ST/.checkpoints-trusted-since"

  step "$1: the original sent all of it, so its fork sends only what was said in it"
  O="$P/$ORIG.jsonl"
  talk "$O" "$ORIG" 2060 260 original # more than a pipe holds, so a reader that stops early would show
  goes "$O" "$ORIG"
  F="$P/bbbb2222-fork.jsonl"
  fork_of "$O" "$F" bbbb2222-fork
  COPY=$(size "$F")
  # What only looks like the mark: words about it, and a record of another transcript in a result.
  "$RIG_PY" - "$F" <<'EOF'
import json, sys
mark = {"sessionId": "cccc", "messageUuid": "dddd"}
own = [{"type": "user", "uuid": "u1", "sessionId": "bbbb2222-fork", "timestamp": "2060-01-02T00:00:00.000Z", "message": {"role": "user", "content": 'A copy has "forkedFrom":{"sessionId":"x"} in it. OWN 1'}},
       {"type": "user", "uuid": "u2", "sessionId": "bbbb2222-fork", "timestamp": "2060-01-02T00:00:01.000Z", "message": {"role": "user", "content": "OWN 2"}, "toolUseResult": {"record": {"uuid": "u0", "forkedFrom": mark}}}]
with open(sys.argv[1], "a", encoding="utf-8") as fh:
    fh.writelines(json.dumps(r, separators=(",", ":")) + "\n" for r in own)
EOF
  goes "$F" bbbb2222-fork
  assert_eq "$(($(size "$F") - COPY))" "$(sent bbbb2222-fork)" "exactly its own bytes were sent"
  assert_eq "2" "$(stub_concat '.session_uri=="session:bbbb2222-fork"' '.transcript' | grep -c OWN)" "both of its own records"
  assert_eq "0" "$(stub_concat '.session_uri=="session:bbbb2222-fork"' '.transcript' | grep -c 'original [0-9]')" "and nothing of the original"
  assert_eq "$COPY" "$(stub_field '.session_uri=="session:bbbb2222-fork"' '.flush_offset' | head -1)" "from the byte behind the copy"
  assert_eq "aaaa1111" "$(stub_field '.session_uri=="session:bbbb2222-fork"' '.flush_branch_of' | head -1)" "and it names its original"
  assert_eq "$(size "$F")" "$(cat "$ST/bbbb2222-fork.offset")" "its checkpoint is its end"
  assert_eq "1" "$(log_count "branch of aaaa1111: seeded offset=$COPY ")" "one line says so"

  step "$1: a fork of that fork, which says nothing itself"
  G="$P/cccc3333-second.jsonl"
  fork_of "$F" "$G" cccc3333-second
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$G" "$HOME/work/acme" cccc3333-second PreCompact)"
  wait_log "branch of bbbb2222: seeded offset=$(size "$G") " 30 || fail "the second fork was not cut: $(tail -3 "$LOGF" | tr '\n' '|')"
  settle
  assert_eq "0" "$(sent cccc3333-second)" "nothing to send"

  step "$1: an older Claude Code copied the fork byte for byte: that seed is the later one"
  H="$P/dede1212-bytes.jsonl"
  cp "$F" "$H"
  talk "$H" dede1212-bytes 2060 2 bytes
  goes "$H" dede1212-bytes
  assert_eq "$(($(size "$H") - $(size "$F")))" "$(sent dede1212-bytes)" "only what came after that copy was sent"

  step "$1: the original has not sent the last messages yet, or never sent anything: the KB decides"
  talk "$O" "$ORIG" 2060 3 late
  L="$P/dddd4444-late.jsonl"
  fork_of "$O" "$L" dddd4444-late
  goes "$L" dddd4444-late
  assert_eq "$(size "$L")" "$(sent dddd4444-late)" "all of it was sent"
  N="$P/eeee5555-none.jsonl"
  U="$P/ffff6666-unsent.jsonl"
  talk "$U" ffff6666-unsent 2060 8 unsent
  fork_of "$U" "$N" eeee5555-none
  goes "$N" eeee5555-none
  assert_eq "$(size "$N")" "$(sent eeee5555-none)" "here too"
  assert_eq "3" "$(log_count 'branch of ')" "no line about a cut"

  step "$1: a conversation from before the stamp goes on in a fork"
  A="$P/abab7777-ancient.jsonl"
  talk "$A" abab7777-ancient 2020 30 ancient
  B="$P/cdcd8888-goes-on.jsonl"
  fork_of "$A" "$B" cdcd8888-goes-on
  COPY=$(size "$B")
  talk "$B" cdcd8888-goes-on 2060 4 today
  : >"$ST/cdcd8888-goes-on.unseeded" # the hooks before this refused it, and left their marker
  touch -d '1 hour ago' "$P"/*.jsonl
  export KB_SWEEP_INTERVAL=1800
  bash "$HOOKS/kb-flush-backfill.sh" >"$HOME/table.txt" 2>&1
  assert_eq "branch" "$(sweep_row_state "$HOME/table.txt" cdcd8888-goes-on "$(size "$B")")" "the sweep's table calls it a branch"
  assert_eq "$(($(size "$B") - COPY))" "$(sweep_row_remain "$HOME/table.txt" cdcd8888-goes-on "$(size "$B")")" "with its own bytes to send"
  assert_eq "unknown" "$(sweep_row_state "$HOME/table.txt" abab7777-ancient "$(size "$A")")" "its original stays the owner's to decide"
  bash "$HOOKS/kb-flush-backfill.sh" --auto
  assert_eq "$(($(size "$B") - COPY))" "$(sent cdcd8888-goes-on)" "the timer's run sent exactly those"
  assert_eq "4" "$(stub_concat '.session_uri=="session:cdcd8888-goes-on"' '.transcript' | grep -c '"today [0-9]')" "what was said since"
  assert_eq "0" "$(sent abab7777-ancient)" "nothing of the old conversation"
  assert_file_missing "$ST/cdcd8888-goes-on.unseeded" "the marker of the refusal is gone"

  step "$1: what a fork said before the stamp may have been sent before, so it is refused as ever"
  C="$P/efef9999-old-fork.jsonl"
  fork_of "$A" "$C" efef9999-old-fork
  talk "$C" efef9999-old-fork 2021 2 past
  talk "$C" efef9999-old-fork 2060 2 now
  export KB_SWEEP_INTERVAL=0
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$C" "$HOME/work/acme" efef9999-old-fork PreCompact)"
  wait_log 'unseeded: refusing to send .* sid=efef9999$' 30 || fail "it was not refused: $(tail -3 "$LOGF" | tr '\n' '|')"
  assert_eq "0" "$(sent efef9999-old-fork)" "nothing was sent"

  step "$1: the hook before this one refused a fork: after an update the end of a turn sends it"
  K="$P/acac9090-refused.jsonl"
  fork_of "$A" "$K" acac9090-refused
  COPY=$(size "$K")
  talk "$K" acac9090-refused 2060 4 later
  : >"$ST/acac9090-refused.unseeded"
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$K" "$HOME/work/acme" acac9090-refused Stop)"
  settle
  assert_eq "0" "$(sent acac9090-refused)" "the mark of the refusal keeps the gate shut"
  install_hooks >/dev/null
  assert_file_missing "$ST/acac9090-refused.unseeded" "the installer takes the mark away"
  assert_eq "$(size "$F")" "$(cat "$ST/bbbb2222-fork.offset")" "and leaves every checkpoint as it was"
  fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$K" "$HOME/work/acme" acac9090-refused Stop)"
  wait_log 'flush .* ok bytes=.* ev=Stop sid=acac9090$' 60 || fail "it never went: $(tail -3 "$LOGF" | tr '\n' '|')"
  assert_eq "$(($(size "$K") - COPY))" "$(sent acac9090-refused)" "exactly what was said in the fork"

  step "$1: KB_FLUSH_BRANCH_SCAN=0 switches it off"
  D="$P/baba0000-off.jsonl"
  fork_of "$O" "$D" baba0000-off
  KB_FLUSH_BRANCH_SCAN=0 goes "$D" baba0000-off
  assert_eq "$(size "$D")" "$(sent baba0000-off)" "all of it was sent"
}
