"""install.sh on a machine that already has something: settings, a config, tokens.

The shipped installer is run for real under a throwaway HOME, once per JSON tool (jq, and
the python3 fallback of a box without jq), because the two must do the same to the same file.

* settings.json belongs to the user. An update takes out the KB's own hooks and nothing
  else, also where both stand in one entry; a file that cannot be parsed is left alone and
  the run fails; the file keeps its mode and its symlink, and a copy of it as it was stays.
* A one-time code on a machine that is set up adds ONE project's token and changes nothing
  else. A code that brings no token is never passed over in silence: exit 3, with the reason.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kbcore import enrolment, principals, scope
from tests.test_capture_funnel import (
    INSTALL,
    _hook_home,
    _run_hook,
    _shadow_jq,
    _shell_fn,
    _shipped_manifest,
    requires_curl,
)
from tests.test_session_mail_client import app, server  # noqa: F401 — fixtures

EVENTS = ("PreCompact", "SessionEnd", "SessionStart", "UserPromptSubmit", "PreToolUse", "Stop")

both_json_tools = pytest.mark.parametrize("tool", ["jq", "python"])


def _env(home: Path, tool: str) -> dict[str, str]:
    binp = home / "bin"
    binp.mkdir(exist_ok=True)
    if tool == "python":
        _shadow_jq(binp)
    return {"PATH": f"{binp}:{os.environ.get('PATH', '/usr/bin:/bin')}"}


def _stub(home: Path, name: str, body: str) -> None:
    """A program that the installer finds before the real one, which is ``REAL`` in ``body``."""
    path = home / "bin" / name
    path.write_text("#!/usr/bin/env bash\n" + body.replace("REAL", shutil.which(name)) + "\n")
    path.chmod(0o755)


def _settings(home: Path) -> Path:
    return home / ".claude" / "settings.json"


def _dispatch(home: Path) -> str:
    return str(home / ".claude" / "hooks" / "kb-hook-dispatch.sh")


def _commands(settings: Path, event: str) -> list[str]:
    """What every hook of the event runs, whichever entry it stands in."""
    entries = json.loads(settings.read_text(encoding="utf-8-sig"))["hooks"].get(event, [])
    return [
        " ".join(h["args"]) if h.get("args") else h["command"]
        for entry in entries
        for h in entry["hooks"]
    ]


# ------------------------------------------------- the user's hooks in our entry


def _shared_settings(home: Path) -> str:
    """The user's hooks in ONE entry with the KB's: before it, behind it, around it, in the
    form Windows needs (args), and with a script that older versions registered."""
    ours = _dispatch(home)
    old = str(home / ".claude" / "hooks" / "notify-complete.sh")
    cmd = lambda c, **kw: {"type": "command", "command": c, **kw}  # noqa: E731
    data = {
        "model": "opus",
        "hooks": {
            "Stop": [{"matcher": "", "hooks": [cmd(f"{ours} Stop", timeout=15), cmd("say done")]}],
            "UserPromptSubmit": [
                {"matcher": "", "hooks": [cmd("log-prompt"), cmd(f"{ours} UserPromptSubmit")]}
            ],
            "SessionEnd": [
                {
                    "matcher": "",
                    "hooks": [
                        cmd("tidy"),
                        cmd("C:\\Git\\bin\\bash.exe", args=[ours, "SessionEnd"]),
                        cmd("backup"),
                        cmd(old),
                    ],
                }
            ],
            "PreCompact": [
                {"matcher": "", "hooks": [cmd(f"{ours} PreCompact")]},
                {"matcher": "manual", "hooks": []},
            ],
            "PreToolUse": [{"matcher": "Bash", "hooks": [cmd("ask-first")]}],
            "PostToolUse": [{"matcher": "Bash", "hooks": [cmd("lint")]}],
        },
    }
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


@both_json_tools
def test_an_update_takes_only_our_own_hooks_out_of_a_shared_entry(tmp_path, tool: str):
    """The user's command behind ours was deleted with it; one in front of ours kept the whole
    entry, so the dispatcher stood there twice and every event ran twice."""
    home = _hook_home(tmp_path)
    settings, ours = _settings(home), _dispatch(home)
    settings.write_text(_shared_settings(home))
    for run in ("first", "second"):
        res = _run_hook(INSTALL, {}, home, _env(home, tool))
        assert res.returncode == 0, res.stderr
        found = {ev: _commands(settings, ev) for ev in EVENTS}
        assert found == {
            "PreCompact": [f"{ours} PreCompact"],
            "SessionEnd": ["tidy", "backup", f"{ours} SessionEnd"],
            "SessionStart": [f"{ours} SessionStart"],
            "UserPromptSubmit": ["log-prompt", f"{ours} UserPromptSubmit"],
            "PreToolUse": ["ask-first", f"{ours} PreToolUse"],
            "Stop": ["say done", f"{ours} Stop"],
        }, f"{run} run"
    data = json.loads(settings.read_text())
    assert data["hooks"]["PreCompact"][0] == {"matcher": "manual", "hooks": []}, "not ours: kept"
    assert data["hooks"]["PostToolUse"][0]["hooks"][0]["command"] == "lint"


def test_both_json_tools_write_the_same_bytes(tmp_path):
    home = _hook_home(tmp_path)
    written = {}
    for tool in ("jq", "python"):  # one home: the paths in the file must be the same
        _settings(home).write_text(_shared_settings(home).replace("opus", "opüs — a / b"))
        res = _run_hook(INSTALL, {}, home, _env(home, tool))
        assert res.returncode == 0, res.stderr
        written[tool] = _settings(home).read_bytes()
        for jq in (home / ".claude" / "hooks").glob("jq*"):
            jq.unlink()  # the copy the first run left beside the hooks
    assert written["jq"] == written["python"]


# ----------------------------------------------- a settings.json that is not plain


@both_json_tools
@pytest.mark.parametrize("content", ["", " \n", "\ufeff", "\ufeff{}\r\n"])
def test_an_empty_settings_file_is_filled_in(tmp_path, tool: str, content: str):
    home = _hook_home(tmp_path)
    _settings(home).write_text(content, encoding="utf-8")
    res = _run_hook(INSTALL, {}, home, _env(home, tool))
    assert res.returncode == 0, res.stderr
    for ev in EVENTS:
        assert _commands(_settings(home), ev) == [f"{_dispatch(home)} {ev}"]


@both_json_tools
def test_a_byte_order_mark_costs_no_setting(tmp_path, tool: str):
    """Windows editors write one. The python version took it for broken JSON and put an empty
    object in the place of the user's permissions."""
    home = _hook_home(tmp_path)
    kept = {"permissions": {"allow": ["Bash(ls:*)"]}, "env": {"KEY": "ünicode"}}
    _settings(home).write_text("\ufeff" + json.dumps(kept), encoding="utf-8")
    res = _run_hook(INSTALL, {}, home, _env(home, tool))
    assert res.returncode == 0, res.stderr
    data = json.loads(_settings(home).read_text(encoding="utf-8"))
    assert {k: data[k] for k in kept} == kept
    assert _commands(_settings(home), "Stop") == [f"{_dispatch(home)} Stop"]


@both_json_tools
@pytest.mark.parametrize(
    ("content", "says"),
    [
        (b'{\n  "model": "opus",\n}\n', "line "),  # a comma too many: which line it is
        (b'{\n  "model": "opus"\n', "line "),  # cut off
        (b'["model"]\n', "not one JSON object"),
        (b"null\n", "not one JSON object"),
        ('{"model": "opus"}'.encode("utf-16"), ""),  # PowerShell's ">"
    ],
    ids=["comma", "cut-off", "list", "null", "utf-16"],
)
def test_a_settings_file_that_is_no_object_is_left_alone(tmp_path, tool: str, content, says: str):
    """One version wrote an empty object over it, the other registered nothing; both said
    "registered" and exited 0. Nothing may be touched: no hook runs from such a file, and a
    one-time code must still be good once it is corrected."""
    home = _hook_home(tmp_path)
    _settings(home).write_bytes(content)
    res = _run_hook(INSTALL, {}, home, _env(home, tool))
    assert res.returncode == 1, res.stdout + res.stderr
    assert "NOT registered" in res.stderr and says in res.stderr, res.stderr
    assert "Traceback" not in res.stderr
    assert "registered)" not in res.stdout, "it reports a success it did not have"
    assert _settings(home).read_bytes() == content
    assert sorted(p.name for p in (home / ".claude").rglob("*")) == ["hooks", "settings.json"]


@both_json_tools
def test_a_warning_of_the_json_tool_says_nothing_about_the_file(tmp_path, tool: str):
    """A locale that is not installed, a library that is gone, JQ_COLORS: many a tool prints a
    warning at every start. It read as "cannot be used: <the warning>", about a file that was
    fine, and the machine could not be updated any more."""
    home = _hook_home(tmp_path)
    env = _env(home, tool)
    program = "jq" if tool == "jq" else "python3"
    _stub(home, program, 'echo "a harmless warning" >&2; exec REAL "$@"')
    _settings(home).write_text('{"model": "opus"}\n')
    res = _run_hook(INSTALL, {}, home, env)
    assert res.returncode == 0, res.stderr
    assert _commands(_settings(home), "Stop") == [f"{_dispatch(home)} Stop"]

    _settings(home).write_text('{\n  "model": "opus",\n}\n')
    res = _run_hook(INSTALL, {}, home, env)
    assert res.returncode == 1
    (why,) = [ln for ln in res.stderr.splitlines() if "cannot be used" in ln]
    assert "line " in why and "harmless" not in why, "it blames the warning, not the comma"


@both_json_tools
@pytest.mark.parametrize("mode", [0o600, 0o644])
def test_the_settings_file_keeps_its_mode_and_its_link_and_a_copy(tmp_path, tool: str, mode: int):
    """`env` can hold keys, and many people link the file from a dotfiles repository."""
    home = _hook_home(tmp_path)
    real = tmp_path / "dot files" / "claude settings.json"
    real.parent.mkdir()
    before = '{"env": {"SECRET": "x"}}\n'
    real.write_text(before)
    real.chmod(mode)
    _settings(home).symlink_to(os.path.relpath(real, _settings(home).parent))
    res = _run_hook(INSTALL, {}, home, _env(home, tool))
    assert res.returncode == 0, res.stderr
    assert _settings(home).is_symlink() and not real.is_symlink()
    assert real.stat().st_mode & 0o777 == mode
    assert _commands(real, "Stop") == [f"{_dispatch(home)} Stop"]
    copy = home / ".claude" / "settings.json.kb-bak"
    assert copy.read_text() == before and not copy.is_symlink()
    assert copy.stat().st_mode & 0o777 == mode
    assert str(copy) in res.stdout, "the person is told where the copy is"
    assert [p.name for p in real.parent.iterdir()] == [real.name], "something was left behind"

    after = real.stat().st_mtime_ns
    res = _run_hook(INSTALL, {}, home, _env(home, tool))
    assert res.returncode == 0, res.stderr
    assert real.stat().st_mtime_ns == after, "a run with nothing to change rewrote the file"
    assert copy.read_text() == before, "and the copy of the original is gone"


@both_json_tools
def test_a_read_only_settings_file_can_be_updated_more_than_once(tmp_path, tool: str):
    """The copy has the file's mode. So the second run that had something to change could not
    write the copy, and from then on every update failed."""
    home = _hook_home(tmp_path)
    for model in ("opus", "sonnet"):  # the person changes a setting in between
        _settings(home).unlink(missing_ok=True)
        _settings(home).write_text(f'{{"model": "{model}"}}\n')
        _settings(home).chmod(0o444)
        res = _run_hook(INSTALL, {}, home, _env(home, tool))
        assert res.returncode == 0, res.stderr
        assert _settings(home).stat().st_mode & 0o777 == 0o444
        assert _commands(_settings(home), "Stop") == [f"{_dispatch(home)} Stop"]
        copy = home / ".claude" / "settings.json.kb-bak"
        assert copy.read_text() == f'{{"model": "{model}"}}\n'


@both_json_tools
@pytest.mark.parametrize(
    ("program", "file", "says"),
    [("mv", "settings.json", ": it could"), ("cp", "settings.json.kb-bak", "kb-bak could")],
    ids=["the file", "its copy"],
)
def test_a_settings_file_that_cannot_be_replaced_is_a_failure(
    tmp_path, tool: str, program: str, file: str, says: str
):
    home = _hook_home(tmp_path)
    before = '{"model": "opus"}\n'
    _settings(home).write_text(before)
    env = _env(home, tool)
    # A full disk, a read-only folder, a file that Windows keeps open.
    _stub(home, program, f'case "$*" in */{file}) exit 1 ;; esac; exec REAL "$@"')
    res = _run_hook(INSTALL, {}, home, env)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "NOT registered" in res.stderr and "registered)" not in res.stdout
    assert f"{says} not be written" in res.stderr, "it names the wrong file"
    assert _settings(home).read_text() == before
    assert not list((home / ".claude").glob("*.kbtmp.*")), "a half-written file stays behind"


@pytest.mark.parametrize("answer", ["", 'REAL "$@"'], ids=["no digest", "digest but failed"])
def test_a_signed_install_needs_a_working_digest_program(tmp_path, answer):
    home = _hook_home(tmp_path)
    env = _env(home, "jq")
    _stub(home, "sha256sum", f"{answer}\nexit 1")
    manifest = home / "manifest"
    manifest.write_text(_shipped_manifest()[1])
    env.update(KB_REST_URL=KB, KB_SETUP_MANIFEST_FILE=str(manifest), KB_SETUP_RELEASED="1700000000")
    done = _run_hook(INSTALL, {}, home, env)
    assert done.returncode != 0
    assert not (home / ".claude" / "hooks" / ".setup-version").exists()


def test_a_first_install_leaves_no_copy_of_an_empty_file(tmp_path):
    home = _hook_home(tmp_path)
    res = _run_hook(INSTALL, {}, home, _env(home, "jq"))
    assert res.returncode == 0, res.stderr
    assert _commands(_settings(home), "Stop") == [f"{_dispatch(home)} Stop"]
    assert not (home / ".claude" / "settings.json.kb-bak").exists()


# --------------------------------------------------- a code on a machine that is set up

FAKE_CODE = "kbe_" + "b" * 32
FAKE_TOKEN = "kbg_" + "c" * 43
OTHER_TOKEN = "kbg_" + "d" * 43
THIRD_TOKEN = "kbg_" + "e" * 43
KB = "https://api.example.com"

_KB_CURL = r"""#!/usr/bin/env bash
# The KB, as far as the installer talks to it. Records every request; never a network.
N=$(( $(cat "$CURL_REC/.n" 2>/dev/null || echo 0) + 1 ))
printf '%s' "$N" >"$CURL_REC/.n"
printf '%s\n' "$*" >"$CURL_REC/argv.$N"
cat >"$CURL_REC/stdin.$N"
case "$*" in
  *"/api/enrol "*) printf '%s' "$CURL_ENROL_REPLY"; exit "${CURL_ENROL_RC:-0}" ;;
  *"/api/setup/notify.env") # for the owner and an unused code, never for a project's token
    grep -q "Bearer kbe_" "$CURL_REC/stdin.$N" || exit 22
    printf 'NTFY_TOPIC=somewhere\n' ;;
  *"/api/setup/manifest.json")
    [ -n "${CURL_MANIFEST:-}" ] || exit 22
    printf '%s' "$CURL_MANIFEST" ;;
  *"/api/mail/whoami?project=second-repo") # for the machine's own, live token only
    grep -q "Bearer ${CURL_OWN:-none}\"" "$CURL_REC/stdin.$N" || exit "${CURL_OWN_RC:-22}" ;;
  *) exit 22 ;;
esac
"""


def _enrol(tmp_path: Path, home: Path, tool: str, reply: str = "", **env: str):
    """Run the block's last line: install.sh with a code and the KB's address."""
    full = _env(home, tool)
    rec = tmp_path / "rec"
    rec.mkdir(exist_ok=True)
    for name, body in (("curl", _KB_CURL), ("hostname", "#!/bin/sh\necho test-pc\n")):
        (home / "bin" / name).write_text(body)
        (home / "bin" / name).chmod(0o755)
    full |= {"CURL_REC": str(rec), "KB_ENROL_CODE": FAKE_CODE, "KB_REST_URL": KB}
    full |= {"CURL_ENROL_REPLY": reply}
    return _run_hook(INSTALL, {}, home, {k: v for k, v in (full | env).items() if v is not None})


def _sent(tmp_path: Path) -> list[str]:
    """The machine name of every redemption that was tried."""
    return [
        json.loads(argv.split(" -d ", 1)[1])["machine"]
        for f in sorted((tmp_path / "rec").glob("argv.*"), key=lambda f: int(f.suffix[1:]))
        if "/api/enrol " in (argv := f.read_text())
    ]


def _reply(**fields) -> str:
    body = {"token": FAKE_TOKEN, "is_owner": False, "principal": "second-repo@test-pc"}
    return json.dumps(body | {"project": "second-repo", "warning": None} | fields)


def _set_up(home: Path, config: str = f"KB_REST_URL={KB}\n") -> tuple[Path, Path]:
    config_file, tokens = home / ".claude" / "kb-flush.env", home / ".claude" / "kb-tokens.env"
    config_file.write_text(config)
    tokens.write_text(f"# mine\nKB_TOKEN_SECOND_REPO=kbg_dead\nKB_TOKEN_FIRST={OTHER_TOKEN}\n")
    for f in (config_file, tokens):
        f.chmod(0o600)
    return config_file, tokens


@both_json_tools
@pytest.mark.parametrize(
    "config",
    [
        f"KB_REST_URL={KB}\n",
        f'# note\r\nexport KB_REST_URL="{KB}/"  # ours\r\nKB_TOKEN=\r\n',
        f"KB_REST_URL=https://old.example.com\nKB_REST_URL={KB}\nKB_SWEEP_TIMER=0\n",
    ],
    ids=["plain", "quoted-crlf", "last-line-wins"],
)
def test_a_code_adds_one_project_to_a_machine_that_is_set_up(tmp_path, tool: str, config: str):
    """It was ignored without a word, so the token of every further project was pasted through
    a chat. Now only that project's line changes."""
    home = _hook_home(tmp_path)
    config_file, tokens = _set_up(home, config)
    before = config_file.read_bytes()
    res = _enrol(tmp_path, home, tool, _reply())
    assert res.returncode == 0, res.stderr
    assert tokens.read_text() == (
        f"# mine\nKB_TOKEN_FIRST={OTHER_TOKEN}\nKB_TOKEN_SECOND_REPO={FAKE_TOKEN}\n"
    )
    assert tokens.stat().st_mode & 0o777 == 0o600
    assert config_file.read_bytes() == before, "kb-flush.env was touched"
    assert not (home / ".claude" / "notify.env").exists(), "it turned notifications on"
    assert "KB_TOKEN_SECOND_REPO" in res.stdout and "kept existing" in res.stdout
    assert "session mail" not in res.stdout, "this one is the machine's own"
    said = res.stdout + res.stderr
    assert FAKE_TOKEN not in said and FAKE_CODE not in said
    assert not any(FAKE_CODE in f.read_text() for f in (tmp_path / "rec").glob("argv.*"))
    assert _commands(_settings(home), "Stop") == [f"{_dispatch(home)} Stop"]


@both_json_tools
def test_a_persons_token_is_filed_under_the_project_it_was_asked_for(tmp_path, tool: str):
    """A grantee's token names no project. On a new machine it is the shared one; on a machine
    that is set up it must not become that, and it must not get lost either."""
    reply = _reply(project=None, code_project="second-repo", principal="alice-test-pc")
    home = _hook_home(tmp_path / "set up")
    config_file, tokens = _set_up(home)
    before = config_file.read_bytes()
    res = _enrol(tmp_path / "set up", home, tool, reply)
    assert res.returncode == 0, res.stderr
    assert "session mail does not take it" in res.stdout, "nobody says what it is not good for"
    assert f"KB_TOKEN_SECOND_REPO={FAKE_TOKEN}\n" in tokens.read_text()
    assert config_file.read_bytes() == before

    new = _hook_home(tmp_path / "new")
    assert _enrol(tmp_path / "new", new, tool, reply).returncode == 0
    assert f"KB_TOKEN={FAKE_TOKEN}\n" in (new / ".claude" / "kb-flush.env").read_text()
    assert "NTFY_TOPIC" in (new / ".claude" / "notify.env").read_text(), "a new one gets them"
    assert not (new / ".claude" / "kb-tokens.env").exists()


@pytest.mark.parametrize("asked", [{"CURL_OWN": "kbg_dead"}, {"CURL_OWN_RC": "28"}])
def test_a_persons_token_does_not_take_the_place_of_the_machines_own(tmp_path, asked: dict):
    """Only the machine's own token (<project>@<machine>) proves it to session mail. Replaced by
    the token of the person who works there, its mail ended without a word. A KB that does not
    answer in time (28) has not said that the token is no good."""
    home = _hook_home(tmp_path)
    tokens = _set_up(home)[1]
    before = tokens.read_bytes()
    reply = _reply(project=None, code_project="second-repo", principal="alice-test-pc")
    res = _enrol(tmp_path, home, "jq", reply, **asked)
    assert res.returncode == 3, res.stdout + res.stderr
    assert "NOT stored: KB_TOKEN_SECOND_REPO" in res.stderr and "session mail" in res.stderr
    assert tokens.read_bytes() == before
    argv = "".join(f.read_text() for f in (tmp_path / "rec").glob("argv.*"))
    for text in (res.stdout + res.stderr, argv):
        assert FAKE_TOKEN not in text and "kbg_dead" not in text, "a token was shown"

    # Another token of a person, or a dead one, proves nothing: that one is replaced. And so is
    # the machine's own by its next one, which the KB has put in its place by then.
    assert _enrol(tmp_path, home, "jq", reply, CURL_OWN="none").returncode == 0
    assert f"KB_TOKEN_SECOND_REPO={FAKE_TOKEN}\n" in tokens.read_text()
    tokens.write_bytes(before)
    assert _enrol(tmp_path, home, "jq", _reply(), CURL_OWN="kbg_dead").returncode == 0
    assert f"KB_TOKEN_SECOND_REPO={FAKE_TOKEN}\n" in tokens.read_text()


def test_a_token_without_a_project_is_not_lost_without_a_word(tmp_path):
    home = _hook_home(tmp_path)
    tokens = _set_up(home)[1]
    before = tokens.read_bytes()
    res = _enrol(tmp_path, home, "jq", _reply(project=None, code_project=None))
    assert res.returncode == 3, res.stdout + res.stderr
    assert "NOT stored: the KB did not say for which project" in res.stderr
    assert tokens.read_bytes() == before and FAKE_TOKEN not in res.stdout + res.stderr


@pytest.mark.parametrize(
    ("end", "encoding"), [("\r\n", "utf-16-le"), ("", "utf-8")], ids=["powershell", "no-line-end"]
)
def test_a_line_that_was_added_by_hand_costs_no_token(tmp_path, end: str, encoding: str):
    """`echo KB_TOKEN_GLOBEX=... >> kb-tokens.env` in Windows PowerShell appends UTF-16. The
    hooks read it, because bash drops the NULs. grep took the file for binary and printed not
    one line of it, so the new token was all that was left, and the run reported success."""
    home = _hook_home(tmp_path)
    tokens = _set_up(home)[1]
    plain = f"KB_TOKEN_FIRST={OTHER_TOKEN}\n".encode()
    tokens.write_bytes(plain + f"KB_TOKEN_GLOBEX={THIRD_TOKEN}{end}".encode(encoding))
    res = _enrol(tmp_path, home, "jq", _reply())
    assert res.returncode == 0, res.stderr
    assert tokens.read_bytes().splitlines() == [
        f"KB_TOKEN_FIRST={OTHER_TOKEN}".encode(),
        f"KB_TOKEN_GLOBEX={THIRD_TOKEN}".encode(),
        f"KB_TOKEN_SECOND_REPO={FAKE_TOKEN}".encode(),
    ]


@pytest.mark.parametrize("trouble", ["full disk", "no rename"])
def test_the_other_projects_tokens_survive_a_write_that_fails(tmp_path, trouble: str):
    """The new line is one token; the file may hold a dozen."""
    home = _hook_home(tmp_path)
    before = _set_up(home)[1].read_bytes()
    env = _env(home, "jq")
    if trouble == "full disk":  # the new file is there, and nothing can be written to it
        full = 'case "$*" in */kb-tokens.env.*) exec ln -s /dev/full "${@: -1}" ;; esac'
        _stub(home, "install", f'{full}; exec REAL "$@"')
    else:
        _stub(home, "mv", 'case "$*" in */kb-tokens.env) exit 1 ;; esac; exec REAL "$@"')
    res = _enrol(tmp_path, home, "jq", _reply(), **env)
    assert res.returncode == 3 and "NOT stored" in res.stderr, res.stdout + res.stderr
    assert (home / ".claude" / "kb-tokens.env").read_bytes() == before
    left = [p.name for p in (home / ".claude").iterdir() if p.name.startswith("kb-tokens")]
    assert left == ["kb-tokens.env"], "a file with tokens, or the lock, stays behind"
    assert _commands(_settings(home), "Stop") == [f"{_dispatch(home)} Stop"], "hooks all the same"


def test_two_sessions_that_add_a_project_each_keep_both_tokens(tmp_path):
    """Both runs copied the file and put their copy in its place. The later copy took away the
    token of the earlier run, which had reported success; at worst the file was empty."""
    home = _hook_home(tmp_path)
    tokens = _set_up(home)[1]
    lock = tokens.with_name("kb-tokens.env.lock")
    lock.touch()  # the other run has read the file just now ...
    copy = tokens.read_text()
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(_enrol, tmp_path, home, "jq", _reply())
        until = time.monotonic() + 30
        while time.monotonic() < until and not ((tmp_path / "rec").is_dir() and _sent(tmp_path)):
            time.sleep(0.05)
        time.sleep(0.5)
        tokens.write_text(copy + f"KB_TOKEN_THIRD={THIRD_TOKEN}\n")  # ... and now replaces it
        lock.unlink()
        res = run.result()
    assert res.returncode == 0, res.stderr
    assert tokens.read_text() == (
        f"# mine\nKB_TOKEN_FIRST={OTHER_TOKEN}\nKB_TOKEN_THIRD={THIRD_TOKEN}\n"
        f"KB_TOKEN_SECOND_REPO={FAKE_TOKEN}\n"
    )
    assert not lock.exists()


def test_many_runs_at_the_same_moment_lose_no_token(tmp_path):
    """The lock must really let one in at a time. mkdir, the usual one, does not everywhere:
    with the Rust coreutils of Ubuntu two racers get it in most rounds."""
    tokens = tmp_path / "kb tokens.env"
    script = (
        _shell_fn(INSTALL, "kb_store_token")
        + '\nfor n in 1 2 3 4 5 6; do kb_store_token "$1$n" x || echo "not stored: $1$n"; done'
    )
    runs = [
        subprocess.Popen(
            ["bash", "-c", script, "-", f"KB_TOKEN_{run}"],
            env=os.environ | {"TOKENS": str(tokens)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for run in "ABCD"
    ]
    assert [run.communicate(timeout=90)[0] for run in runs] == [""] * 4
    names = {f"KB_TOKEN_{run}{n}=x" for run in "ABCD" for n in range(1, 7)}
    assert set(tokens.read_text().splitlines()) == names
    assert [p.name for p in tmp_path.iterdir()] == [tokens.name], "something was left behind"


def test_the_lock_of_a_run_that_died_does_not_stop_the_next_one(tmp_path):
    home = _hook_home(tmp_path)
    tokens = _set_up(home)[1]
    env = _env(home, "jq")
    _stub(home, "sleep", 'echo "$1" >>"$CURL_REC/slept"')
    tokens.with_name("kb-tokens.env.lock").touch()
    res = _enrol(tmp_path, home, "jq", _reply(), **env)
    assert res.returncode == 0, res.stderr
    waited = [float(s) for s in (tmp_path / "rec" / "slept").read_text().split()]
    assert 4 <= sum(waited) <= 6, "it did not wait for the lock, or without end"
    assert f"KB_TOKEN_SECOND_REPO={FAKE_TOKEN}\n" in tokens.read_text()
    assert not tokens.with_name("kb-tokens.env.lock").exists()


@pytest.mark.parametrize(
    ("config", "env", "why"),
    [
        ("KB_DIR=/srv/kb\nUV=/usr/bin/uv\n", {}, "LOCAL mode"),
        ("KB_CONNECTOR=1\nCLAUDE_BIN=/x/claude\n", {}, "claude.ai connector"),
        ("KB_MCP_URL=https://kb.example.com/mcp\nKB_TOKEN=x\n", {}, "over MCP"),
        ("KB_REST_URL=https://api.example.org\n", {}, "sends to https://api.example.org"),
        (f"KB_REST_URL={KB}\n", {"KB_REST_URL": None}, "KB_REST_URL is not set"),
    ],
    ids=["local", "connector", "mcp", "another-kb", "no-address"],
)
def test_a_code_this_machine_cannot_use_is_not_spent(tmp_path, config: str, env: dict, why: str):
    home = _hook_home(tmp_path)
    config_file, tokens = _set_up(home, config)
    before = config_file.read_bytes(), tokens.read_bytes()
    res = _enrol(tmp_path, home, "jq", _reply(), **env)
    assert res.returncode == 3, res.stdout + res.stderr
    last = [ln for ln in res.stderr.splitlines() if ln.startswith("enrol:")]
    assert "NOT used" in last[0] and why in last[0], res.stderr
    if "connector" in why or "MCP" in why:  # what it costs to follow the advice
        assert "every other project here then needs a code of its own" in last[0]
    assert _sent(tmp_path) == [], "the code was spent although nothing can use the token"
    assert (config_file.read_bytes(), tokens.read_bytes()) == before
    assert _commands(_settings(home), "Stop") == [f"{_dispatch(home)} Stop"], "hooks all the same"


@pytest.mark.parametrize(
    ("config", "reply"),
    [
        ("KB_REST_URL=https://kb.lan.example.com\n", ""),  # not sent: a live code of this KB
        (f"KB_REST_URL={KB}\n", '{"error": "acme@test-pc was revoked"}'),  # sent, and not spent
    ],
    ids=["not-sent", "refused"],
)
def test_a_code_that_brings_no_token_still_gets_the_hooks_checked(
    tmp_path, config: str, reply: str
):
    """The run has installed the KB's present scripts. Without the check the old version stamp
    stayed, and from then on every session began with "OUT OF DATE" about hooks that were not."""
    version, manifest = _shipped_manifest()
    home = _hook_home(tmp_path)
    _set_up(home, config)
    stamp = home / ".claude" / "hooks" / ".setup-version"
    stamp.write_text("0123456789ab\n")
    res = _enrol(tmp_path, home, "jq", reply, CURL_MANIFEST=manifest)
    assert res.returncode == 3, res.stdout + res.stderr
    assert stamp.read_text() == f"{version}\n"
    assert not (home / ".claude" / "notify.env").exists(), "it turned notifications on"


@both_json_tools
@pytest.mark.parametrize("state", ["new", "set-up"])
@pytest.mark.parametrize(
    ("reply", "rc", "why"),
    [
        ('{"error": "enrolment code is not valid"}', "0", "refused this code: enrolment code"),
        ("", "7", "NO RESPONSE from https://api.example.com"),
        ('{"token": "kbg_cut-of', "18", "NO RESPONSE from https://api.example.com"),
        ("<html>a proxy</html>", "0", "not JSON"),
        (_reply(token=FAKE_TOKEN + "\nEXTRA=1"), "0", "invalid token"),
        (_reply(token=FAKE_TOKEN + "\n", project=None), "0", "invalid token"),
        (_reply(token=FAKE_TOKEN[:-1] + "+"), "0", "invalid token"),
        (_reply(token=FAKE_TOKEN[:-1]), "0", "invalid token"),
        (_reply() + _reply(), "0", "invalid token"),
    ],
    ids=[
        "refused",
        "unreachable",
        "cut-off",
        "proxy-page",
        "extra-line",
        "shared",
        "plus",
        "short",
        "two",
    ],
)
def test_a_code_that_does_not_work_says_why(tmp_path, tool, state, reply: str, rc: str, why: str):
    """Without a network, and with a proxy's page for an answer, the run ended in the middle
    with curl's or jq's exit code and not one word."""
    home = _hook_home(tmp_path)
    before = _set_up(home)[1].read_bytes() if state == "set-up" else b""
    res = _enrol(tmp_path, home, tool, reply, CURL_ENROL_RC=rc)
    assert res.returncode == 3, res.stdout + res.stderr
    assert "NOT used" in res.stderr and why in res.stderr, res.stderr
    assert "kbg_" not in res.stdout + res.stderr, "part of a token was printed"
    if state == "new":
        assert not (home / ".claude" / "kb-flush.env").exists(), "it looks set up and is not"
        assert not (home / ".claude" / "kb-tokens.env").exists()
    else:
        assert (home / ".claude" / "kb-tokens.env").read_bytes() == before
        assert _commands(_settings(home), "Stop") == [f"{_dispatch(home)} Stop"]


@both_json_tools
def test_the_machine_can_be_given_a_name_of_its_own(tmp_path, tool: str):
    """Git Bash and WSL on one PC have one host name. The second one to enrol took over the
    first one's token, and with it its mail."""
    home = _hook_home(tmp_path / "a")
    config = home / ".claude" / "kb-flush.env"
    res = _enrol(tmp_path / "a", home, tool, _reply(), KB_MACHINE="pc-wsl")
    assert res.returncode == 0, res.stderr
    assert f"KB_REST_URL={KB}\nKB_MACHINE=pc-wsl\n" in config.read_text()
    res = _enrol(tmp_path / "a", home, tool, _reply(project="third"))  # the next code: kept
    assert res.returncode == 0, res.stderr
    res = _enrol(tmp_path / "a", home, tool, _reply(project="fourth"), KB_MACHINE="other")
    assert _sent(tmp_path / "a") == ["pc-wsl", "pc-wsl", "other"]

    plain = _hook_home(tmp_path / "b")
    assert _enrol(tmp_path / "b", plain, tool, _reply()).returncode == 0
    assert _sent(tmp_path / "b") == ["test-pc"]
    assert "KB_MACHINE" not in (plain / ".claude" / "kb-flush.env").read_text()

    # The hooks run that file, so only a plain name may get into it.
    odd = _hook_home(tmp_path / "c")
    name = "x; touch $HOME/ran"
    assert _enrol(tmp_path / "c", odd, tool, _reply(), KB_MACHINE=name).returncode == 0
    assert _sent(tmp_path / "c") == [name]
    assert "touch" not in (odd / ".claude" / "kb-flush.env").read_text()


@both_json_tools
def test_the_kbs_warning_reaches_the_person(tmp_path, tool: str):
    home = _hook_home(tmp_path)
    _set_up(home)
    warning = "this replaced the live token second-repo@test-pc, last used 2026-12-22 14:03 UTC"
    res = _enrol(tmp_path, home, tool, _reply(warning=warning))
    assert res.returncode == 0, res.stderr
    assert f"WARNING: {warning}" in res.stderr
    assert "WARNING" not in _enrol(tmp_path, home, tool, _reply()).stderr


# --------------------------------------------------- the installer and the real KB


@requires_curl
def test_the_installer_and_the_kb_agree(server, tmp_path):  # noqa: F811 — the fixture
    """Everything above has a KB of its own making, and the KB's tests a machine of theirs. Here
    the real installer talks to the real REST app: a new machine, a further project, a machine
    that was set up again, and the person who works at it."""
    home = _hook_home(tmp_path)
    path = _env(home, "jq")["PATH"]
    (home / "bin" / "hostname").write_text("#!/bin/sh\necho test-pc\n")
    (home / "bin" / "hostname").chmod(0o755)
    tokens_env = home / ".claude" / "kb-tokens.env"

    def block(issuer: scope.Principal, project: str):
        with scope.use_principal(issuer):
            code = enrolment.create_code(project=project).code
        env = {"PATH": path, "KB_ENROL_CODE": code, "KB_REST_URL": server}
        res = _run_hook(INSTALL, {}, home, env)
        lines = dict(ln.split("=", 1) for ln in tokens_env.read_text().splitlines())
        held = {key: principals.resolve_token(token) for key, token in lines.items()}
        return res, {key: p.name if p else "dead" for key, p in held.items()}

    res, held = block(scope.OWNER, "acme")
    assert (res.returncode, res.stderr) == (0, "")
    res, held = block(scope.OWNER, "My_Repo")
    assert (res.returncode, res.stderr) == (0, "")
    assert held == {"KB_TOKEN_ACME": "acme@test-pc", "KB_TOKEN_MY_REPO": "my-repo@test-pc"}
    stamp = home / ".claude" / "hooks" / ".setup-version"
    assert stamp.read_text() == f"{_shipped_manifest()[0]}\n"

    before = tokens_env.read_text()
    res, held = block(scope.OWNER, "acme")
    assert res.returncode == 0 and "replaced the live token acme@test-pc" in res.stderr
    assert held["KB_TOKEN_ACME"] == "acme@test-pc" and tokens_env.read_text() != before

    principals.create_principal("bob", kind="token", role="contributor")
    for project in ("acme", "globex"):
        principals.grant("bob", project, rw=True)
    bob, before = principals.resolve_name("bob"), tokens_env.read_text()
    res, held = block(bob, "acme")
    assert res.returncode == 3 and "NOT stored: KB_TOKEN_ACME" in res.stderr, res.stderr
    assert tokens_env.read_text() == before, "the machine lost its own token, and its mail"
    res, held = block(bob, "globex")
    assert res.returncode == 0, res.stderr
    assert held["KB_TOKEN_GLOBEX"].startswith("bob-test-pc") and len(held) == 3
