#!/usr/bin/env bash
# IMAGE: bash32
# CASE: a refused upload says why, in the lines that the sweep and the brief already read.
# PINS (flush-session-to-kb.sh kb_plain / kb_refusal / kb_token_refused, kb-mcp-call.sh):
#   * the hook deleted the KB's answer unread and logged a bare number; over MCP it logged
#     `(err)`, after a guess ("auth/url?") in a line of its own;
#   * now the reason stands in the FAILED line, and the sweep's own line repeats it;
#   * a refused token (401) is a NEEDS TOKEN line that names the call to make, for the shared
#     token and for the project's own one, over REST and over MCP alike: never `will resume`,
#     never a token's value. The next session's brief shows it, also after a sweep, whose own
#     line is then the newest. Over MCP it adds that the public address takes no token at all;
#   * an MCP server that does not answer reads HTTP 000, as REST does.
# Everything on the rig's bash and on the bash 3.2 of macOS.
. /rig/lib.sh

WRONG=kbg_wrong00000000000000000000000000000000000
one() { grep -c . "$LOGF" 2>/dev/null || true; } # lines in the log

for shell in new old; do
  for mode in rest mcp; do
    RIG_BASEPATH=/usr/local/bin:/usr/bin:/bin
    [ "$shell" = old ] && RIG_BASEPATH="/opt/bash32:$RIG_BASEPATH"
    new_home "why-$shell-$mode"
    stub_reset
    "cfg_$mode"
    install_hooks >/dev/null
    export KB_SWEEP_INTERVAL=0
    ST="$HOOKS/state"
    PROJ="$HOME/.claude/projects/-why"
    mkdir -p "$PROJ" "$HOME/work/kb-system" "$HOME/work/acme"
    go() { # <sid> <folder> -- one upload of a session that worked in <folder>
      mk_transcript "$HOME/tail" 20 why
      "$RIG_JQ" -nc --arg c "$HOME/work/$2" --arg s "$1" '{timestamp:"2099-01-01T00:00:00Z",cwd:$c,of:$s}' |
        cat - "$HOME/tail" >"$PROJ/$1.jsonl" # the sweep needs a folder in the first records
      fire "$HOOKS/flush-session-to-kb.sh" "$(flush_event "$PROJ/$1.jsonl" "$HOME/work/$2" "$1" PreCompact)"
      assert_eq "0" "$RC" "$shell/$mode: the hook exits 0"
      wait_log " sid=$(printf '%s' "$1" | cut -c1-8)\$" 40 || fail "$shell/$mode: $1 left no line"
    }

    step "$shell bash $(bash -c 'echo "$BASH_VERSION"'), $mode: the KB refuses the project (a reserved name)"
    go s-reserv kb-system
    SAID="project 'kb-system' is reserved and cannot be targeted remotely"
    [ "$mode" = rest ] && SAID="400: $SAID" || SAID="err: mcp tool rejected: $SAID"
    assert_file_contains "$LOGF" "flush kb-system chunk FAILED ($SAID) at offset 0 — will resume ev=PreCompact sid=s-reserv" \
      "$shell/$mode: its words are in the line"
    assert_eq "1" "$(one)" "$shell/$mode: it is one line"
    assert_file_missing "$ST/s-reserv.retry" "$shell/$mode: a refusal leaves no retry marker"
    touch -d '1 hour ago' "$PROJ/s-reserv.jsonl"
    KB_SWEEP_INTERVAL=1800 bash "$HOOKS/kb-flush-backfill.sh" --push >"$HOME/push.txt" 2>&1
    assert_file_contains "$HOME/push.txt" "FAILED (failed: chunk FAILED ($SAID))" "$shell/$mode: the sweep repeats it"

    step "$shell, $mode: the machine's shared token is refused"
    "cfg_$mode" "$WRONG"
    : >"$LOGF"
    go s-shared acme
    T="$HOME/.claude/kb-tokens.env"
    assert_file_contains "$LOGF" "flush acme NEEDS TOKEN: the KB refused the shared KB_TOKEN (401) and there is no KB_TOKEN_ACME in $T, so" \
      "$shell/$mode: which token, and which one is missing"
    assert_file_contains "$LOGF" 'The KB tool kb_setup(project="acme") prints one block to run on this machine' "$shell/$mode: and the call to make"
    assert_eq "$([ "$mode" = mcp ] && echo 1 || echo 0)" "$(log_count "public address of the KB takes no token there: move $CFG away")" \
      "$shell/$mode: a machine that sends over MCP is told of the other cause, and only that one"

    step "$shell, $mode: the project's own token is refused"
    printf 'KB_TOKEN_ACME=%s\n' "$WRONG" >"$T"
    chmod 600 "$T"
    : >"$LOGF"
    go s-ownbad acme
    assert_file_contains "$LOGF" "flush acme NEEDS TOKEN: the KB refused KB_TOKEN_ACME (401: revoked, replaced or expired), so" "$shell/$mode: that one is named"
    assert_not_contains "$(cat "$LOGF")" "FAILED" "$shell/$mode: no failure that promises to resume"
    assert_not_contains "$(cat "$LOGF")" "kbg_" "$shell/$mode: no token value"
    touch -d '1 hour ago' "$PROJ/s-ownbad.jsonl" "$PROJ/s-shared.jsonl"
    KB_SWEEP_INTERVAL=1800 bash "$HOOKS/kb-flush-backfill.sh" --auto
    assert_file_contains "$LOGF" "backfill s-ownbad acme refused base=0" "$shell/$mode: a sweep tries again, and is refused"
    fire "$HOOKS/kb-session-brief.sh" "$(start_event startup "$HOME/work/acme")"
    assert_contains "$OUT" " backfill " "$shell/$mode: the brief shows the sweep's line, the newest one"
    assert_contains "$OUT" 'NEEDS TOKEN: the KB refused KB_TOKEN_ACME (401: revoked, replaced or expired)' "$shell/$mode: with the token"
    assert_contains "$OUT" 'kb_setup(project="acme") prints one block' "$shell/$mode: and with the call to make"
  done

  step "$shell, mcp: nobody answers at the address"
  sed -i "s|KB_MCP_URL=.*|KB_MCP_URL=http://127.0.0.1:9/mcp|" "$CFG"
  : >"$LOGF"
  go s-nobody acme
  assert_file_contains "$LOGF" "flush acme chunk FAILED (err: no mcp session: HTTP 000) at offset 0 — will resume ev=PreCompact sid=s-nobody" \
    "$shell/mcp: HTTP 000"
done

finish
