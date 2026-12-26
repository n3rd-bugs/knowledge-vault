#!/usr/bin/env bash
# IMAGE: nojq
# CASE: a settings.json that is empty, marked, broken, linked or private
# PINS: the installer reads the file before it changes anything. Empty, or with the
#       byte-order mark of a Windows editor: filled in, and no setting is lost. Not one JSON
#       object: left alone, exit 1, the line is named, nothing else is touched, and a
#       one-time code stays good. The python version used to write an empty object over such
#       a file; the jq version registered nothing; both said "registered" and exited 0.
#       And it replaces the file with a rename that keeps the mode and a symlink, with a copy
#       of the file as it was. Both JSON tools.
. /rig/lib.sh

use() { # <jq|python3>
  if [ "$1" = jq ]; then export KB_JQ="$RIG_JQ"; else unset KB_JQ; fi
}
registered() { "$RIG_JQ" -r '[.hooks[]?[]?.hooks[]?.command] | length' "$SETTINGS" 2>/dev/null; }

for tool in jq python3; do
  use "$tool"

  step "$tool: empty, and with a byte-order mark"
  new_home "$tool empty"
  mkdir -p "$HOME/.claude"
  : >"$SETTINGS"
  install_hooks >/dev/null 2>&1
  assert_eq "0|6" "$?|$(registered)" "an empty file: every event is registered"
  new_home "$tool mark"
  mkdir -p "$HOME/.claude"
  printf '\xef\xbb\xbf{"permissions": {"allow": ["Bash(ls:*)"]}}\r\n' >"$SETTINGS"
  install_hooks >/dev/null 2>&1
  assert_eq "0|6" "$?|$(registered)" "a byte-order mark: every event is registered"
  assert_eq "Bash(ls:*)" "$("$RIG_JQ" -r '.permissions.allow[0]' "$SETTINGS")" "and the permissions are still there"

  step "$tool: not one JSON object"
  new_home "$tool broken"
  mkdir -p "$HOME/.claude"
  stub_reset
  for content in '{\n  "model": "opus",\n}\n' '["opus"]\n' '{} {}\n'; do
    # shellcheck disable=SC2059
    printf "$content" >"$SETTINGS"
    cp "$SETTINGS" "$HOME/before.json"
    KB_ENROL_CODE="kbe_$(printf 'e%.0s' $(seq 1 28))" KB_REST_URL="$STUB" install_hooks >"$HOME/out.txt" 2>"$HOME/err.txt"
    assert_eq "1" "$?" "exit 1 for $(printf '%s' "$content" | head -c 20)"
    assert_contains "$(cat "$HOME/err.txt")" "NOT registered" "and says what is not done"
    if cmp -s "$SETTINGS" "$HOME/before.json"; then pass "the file is as it was"; else fail "the file was changed"; fi
    assert_not_contains "$(cat "$HOME/out.txt")" "registered)" "no success is reported"
    [ "$content" = '["opus"]\n' ] || assert_contains "$(cat "$HOME/err.txt")" "$SETTINGS cannot be used: " "it names the file"
  done
  printf '{\n  "model": "opus",\n}\n' >"$SETTINGS"
  assert_contains "$(install_hooks 2>&1)" "line " "a comma too many: the line is named"
  assert_file_missing "$HOOKS/kb-hook-dispatch.sh" "no script was installed"
  assert_eq "0" "$(stub_total)" "and the code was not even sent"

  step "$tool: a private file behind a link, in a folder with a space"
  new_home "$tool link"
  mkdir -p "$HOME/.claude" "$HOME/dot files"
  printf '{"env": {"SECRET": "x"}}\n' >"$HOME/dot files/settings.json"
  chmod 600 "$HOME/dot files/settings.json"
  ln -s "../dot files/settings.json" "$SETTINGS"
  install_hooks >"$HOME/out.txt" 2>&1
  assert_eq "0|6" "$?|$(registered)" "every event is registered"
  if [ -L "$SETTINGS" ]; then pass "it is still a link"; else fail "the link became a file"; fi
  assert_eq "600" "$(stat -c %a "$HOME/dot files/settings.json")" "and still private"
  assert_eq '{"env": {"SECRET": "x"}}' "$(cat "$SETTINGS.kb-bak")" "the copy is the file as it was"
  assert_eq "600" "$(stat -c %a "$SETTINGS.kb-bak")" "as private as the file"
  assert_eq "settings.json" "$(ls -A "$HOME/dot files")" "nothing half-written is left"
done

finish
