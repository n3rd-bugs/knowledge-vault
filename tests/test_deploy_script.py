"""`make deploy` = scripts/deploy.sh: runbook KB 68364 steps 2-5, guarded and verified.

The old target pulled ghcr.io/astral-sh/uv:latest mid-deploy, ran `docker compose up -d`
without --no-deps, never recreated kb-web, never restarted kb-worker, guarded nothing and
verified nothing. These run the REAL script in a throwaway git repo (real git), with PATH
holding ONLY stubs and an allowlist of real tools: an unstubbed docker, systemctl,
journalctl, curl or uv is "command not found", never the production box (pytest runs on
it). Every stub records its argv and exits 99 on anything it does not expect.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "scripts" / "deploy.sh"
APP = ("kb-mcp", "kb-mcp-public", "kb-rest", "kb-web")
LOCAL = "kb-mcp kb-rest kb-web"  # what a server without the public profile has
NEW = "sha256:" + "a" * 64
OLD = "sha256:" + "b" * 64
FAKE_TOKEN = "kbt_" + "0" * 32  # shaped like a real secret: it must never be printed
REAL_TOOLS = (
    "bash", "env", "sed", "grep", "awk", "date", "sleep", "readlink", "dirname", "mktemp",
    "tee", "rm", "flock", "git", "cat",
    "cmp", "tail", "head", "tr", "touch", "wc", "mkdir",
)  # fmt: skip

_SYSTEMCTL = r"""
W=kb-worker.service
C=kb-consolidate
n() {  # a per-name call counter
  local f="$STUB_DIR/$1" c
  c=$(cat "$f" 2>/dev/null || echo 0)
  echo $((c + 1)) > "$f"
  echo $((c + 1))
}
case "$*" in
  "--user show -p LoadState --value $C.service") echo "${STUB_NIGHTLY_LOAD-loaded}" ;;
  "--user show -p ActiveState --value $C.service") echo "${STUB_NIGHTLY-inactive}" ;;
  "--user show -p LoadState --value $C-boot.service") echo "${STUB_BOOT_LOAD-loaded}" ;;
  "--user show -p ActiveState --value $C-boot.service") echo "${STUB_BOOT-inactive}" ;;
  "--user show -p LoadState --value kb-backup"*.service) echo loaded ;;
  "--user show -p ActiveState --value kb-backup.service") echo "${STUB_BACKUP-inactive}" ;;
  "--user show -p ActiveState --value kb-backup-local.service")
    echo "${STUB_BACKUP_LOCAL-inactive}" ;;
  "--user list-jobs --no-legend") printf '%s' "${STUB_QUEUED-}" ;;
  "--user show -p WorkingDirectory --value $W") echo "${STUB_WORKER_WD}" ;;
  "--user show --timestamp=unix -p ExecMainStartTimestamp --value $W") echo @1700000000 ;;
  "--user show -p ActiveState --value $W") echo "${STUB_WORKER-active}" ;;
  "--user try-restart $W" | "--user restart $W") exit "${STUB_RESTART_RC-0}" ;;
  "--user reset-failed $W") exit 0 ;;
  "--user show -p MainPID --value $W")
    if [ "$(n pid)" -gt 1 ] && [ -n "${STUB_PID_CHANGES-}" ]; then echo 222; else echo 111; fi ;;
  "--user show -p NRestarts --value $W") echo 0 ;;
  *) echo "systemctl stub: unexpected argv: $*" >&2; exit 99 ;;
esac
"""

_DOCKER = r"""
C="compose -p data-server -f $STUB_REPO/docker-compose.yml"
L='{{index .Config.Labels "com.docker.compose.project'
svc_of() { echo "${1#cid-}"; }
new_or_old() {  # the new image once $1 happened, unless a knob keeps the old one
  if [ -f "$STUB_DIR/$1" ] && [ -z "${2-}" ] && [ -z "${STUB_SAME_IMAGE-}" ]; then
    echo "$STUB_NEW"
  else
    echo "$STUB_OLD"
  fi
}
case "$*" in
  "inspect -f $L\"}} kb-mcp") echo "${STUB_PROJECT-data-server}" ;;
  "inspect -f $L.working_dir\"}} kb-mcp") echo "${STUB_LABEL_DIR}" ;;
  "image inspect -f {{.Id}} kb-app:latest")
    # STUB_TAG_BEFORE: the tag already moved before this deploy (an earlier refused build)
    if [ ! -f "$STUB_DIR/built" ] && [ -n "${STUB_TAG_BEFORE-}" ]; then echo "$STUB_TAG_BEFORE"
    else new_or_old built; fi ;;
  "$C build kb-mcp kb-rest")
    if [ -n "${STUB_BUILD_FAIL-}" ]; then
      if [ "${DOCKER_BUILDKIT-}" != 0 ] || [ "$STUB_BUILD_FAIL" = always ]; then
        echo "${STUB_BUILD_FAIL_MSG-ERROR: failed to solve}" >&2
        exit 1
      fi
    fi
    touch "$STUB_DIR/built" ;;
  "$C config --services")  # in Compose's own order, not in ours
    [ -z "${STUB_BAD_COMPOSE-}" ] || exit 15
    printf '%s\n' ${STUB_ENABLED-ntfy kb-web kb-cloudflared kb-rest db kb-mcp-public kb-mcp} ;;
  "$C up -d --no-deps "*kb-mcp-public*)
    if [ -n "${STUB_NO_OAUTH_ENV-}" ]; then
      echo "env file $STUB_REPO/oauth.env not found" >&2
      exit 14
    fi
    [ "$*" = "$C up -d --no-deps kb-mcp kb-mcp-public kb-rest kb-web" ] || exit 99
    touch "$STUB_DIR/up" ;;
  "$C up -d --no-deps kb-mcp kb-rest kb-web") touch "$STUB_DIR/up" ;;
  "$C ps -q kb-mcp-public") [ -n "${STUB_NO_OAUTH_ENV-}" ] || echo cid-kb-mcp-public ;;
  "$C ps -q "*) echo "cid-${@: -1}" ;;
  "$C port kb-mcp 8321") echo 127.0.0.1:8321 ;;
  "$C port kb-rest 8322") echo 127.0.0.1:8322 ;;
  "inspect -f {{.Image}} cid-"*)
    s=$(svc_of "${@: -1}"); v="STUB_STALE_${s//-/_}"
    new_or_old up "${!v-}" ;;
  "inspect -f {{.State.Running}} {{.RestartCount}} {{.State.StartedAt}} cid-"*)
    s=$(svc_of "${@: -1}"); v="STUB_RESTARTS_${s//-/_}"
    at=2026-01-01T00:00:00.000000000Z
    if [ "$(new_or_old up)" = "$STUB_NEW" ]; then
      at=$(date -u -d '+5 seconds' +%Y-%m-%dT%H:%M:%S.000000000Z)
    fi
    echo "true ${!v-0} $at" ;;
  "logs --since "*)
    s=$(svc_of "${@: -1}"); v="STUB_TRACE_${s//-/_}"
    [ -n "${!v-}" ] && echo "Traceback (most recent call last):" >&2
    echo "INFO:     Uvicorn running on http://0.0.0.0:8321 (Press CTRL+C to quit)" >&2
    echo "Traceback (most recent call last): a client error after startup" >&2 ;;
  "inspect -f {{range .Config.Env}}{{println .}}{{end}} cid-"*)
    printf 'KB_TOKEN=%s\nKB_DB_PASSWORD=pw-0000\n' "$STUB_FAKE_TOKEN"
    printf 'KB_PORT=8321\nKB_REST_PORT=8322\n'
    printf 'KB_PUBLIC_URL=https://kb.example.test\nKB_PUBLIC_REST_URL=https://api.example.test\n'
    printf 'KB_WEB_PUBLIC_URL=https://web.example.test/\n' ;;
  "inspect -f {{.State.Running}} kb-cloudflared") echo "${STUB_TUNNEL-true}" ;;
  "inspect -f {{.State.Running}} kb-"*)
    case " ${STUB_RUNNING-kb-mcp kb-mcp-public kb-rest kb-web} " in
      *" ${@: -1} "*) echo true ;;
      *) echo "Error: No such object: ${@: -1}" >&2; exit 1 ;;
    esac ;;
  "tag $STUB_OLD kb-app:latest") rm -f "$STUB_DIR/built" ;;
  "exec cid-kb-rest python -c "*hook_release.releases*) echo "${STUB_NEWEST-$STUB_HOOKS}" ;;
  "exec cid-kb-rest python -c "*setup_manifest.version*) echo "$STUB_HOOKS" ;;
  "exec cid-kb-rest python -c "*) echo "${STUB_OWNER-200}" ;;
  *) echo "docker stub: unexpected argv: $*" >&2; exit 99 ;;
esac
"""

_JOURNALCTL = r"""
case "$*" in
  "--user -u kb-worker.service --since @"*" -o cat --no-pager")
    printf '%s' "${STUB_WORKER_STARTUP-}"
    [ -n "${STUB_NO_READY-}" ] || echo "INFO kbworker.watcher watching inbox /x (poll every 30s)"
    printf '%s' "${STUB_WORKER_LOG-}" ;;
  *) echo "journalctl stub: unexpected argv: $*" >&2; exit 99 ;;
esac
"""

_CURL = r"""
url="${@: -1}"
if [ -n "${STUB_BAD_URL-}" ] && [[ "$url" == *"$STUB_BAD_URL"* ]]; then
  printf '%s' "${STUB_BAD_CODE-200}"
  exit 0
fi
case "$url" in
  http://127.0.0.1:8321/mcp | http://127.0.0.1:8322/api/stats) printf 401 ;;
  https://kb.example.test/mcp | https://api.example.test/api/stats) printf 401 ;;
  https://kb.example.test/.well-known/oauth-authorization-server) printf 200 ;;
  https://web.example.test/) printf 302 ;;
  *) echo "curl stub: unexpected url: $url" >&2; exit 99 ;;
esac
"""

_UV = r"""
case "$*" in
  "sync --frozen --check") exit "${STUB_UV_RC-0}" ;;
  *) echo "uv stub: unexpected argv: $*" >&2; exit 99 ;;
esac
"""

_PYTHON = r"""
I="import kbworker.watcher, kbworker.consolidate, kbmcp.server, kbrest.server, kbweb.server"
case "$1 $2" in
  "-c $I") exit "${STUB_IMPORT_RC-0}" ;;
  "-m kbcore.deploy_check")
    c=$(cat "$STUB_DIR/dbchecks" 2>/dev/null || echo 0)
    c=$((c + 1))
    echo $c > "$STUB_DIR/dbchecks"
    rc_var="STUB_DB_RC_$c"
    echo "${STUB_DB_OUT-no job in flight, schema current}"
    exit "${!rc_var-${STUB_DB_RC-0}}" ;;
  "-m kbcli.main")
    [ "$*" = "-m kbcli.main hooks release --only $STUB_HOOKS" ] || exit 99
    [ -d "$HOME/kb/hook-releases" ] || exit 98  # kb-rest mounts it
    echo "hooks: unchanged since the last release"
    exit "${STUB_SIGN_RC-0}" ;;
  *) echo "python stub: unexpected argv: $*" >&2; exit 99 ;;
esac
"""


def _write_stub(path: Path, body: str) -> None:
    name = path.name
    path.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "{name} $*" >> "$STUB_LOG"\n{body}')
    path.chmod(0o755)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture()
def rig(tmp_path):
    """A live-looking tree (the real script inside a fresh git repo on master) plus a PATH
    of stubs and real tools only."""
    repo = tmp_path / "live"
    for rel in ("src/kbcore/x.py", "migrations/001_init.sql", "pyproject.toml", "uv.lock"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x\n")
    for rel in ("PLAN.md", "Dockerfile", "docker-compose.yml"):
        (repo / rel).write_text("x\n")
    (repo / "scripts").mkdir()
    shutil.copy2(DEPLOY, repo / "scripts" / "deploy.sh")
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "landed")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in REAL_TOOLS:
        real = shutil.which(tool, path="/usr/bin:/bin")
        assert real, f"the rig needs {tool}"
        (bindir / tool).symlink_to(real)
    for name, body in (
        ("systemctl", _SYSTEMCTL),
        ("docker", _DOCKER),
        ("journalctl", _JOURNALCTL),
        ("curl", _CURL),
        ("uv", _UV),
        ("python-stub", _PYTHON),
    ):
        _write_stub(bindir / name, body)
    state = tmp_path / "state"
    state.mkdir()
    env = {
        "PATH": str(bindir),
        "HOME": str(tmp_path),
        "XDG_RUNTIME_DIR": str(tmp_path),
        "STUB_LOG": str(tmp_path / "calls.log"),
        "STUB_DIR": str(state),
        "STUB_REPO": str(repo),
        "STUB_WORKER_WD": str(repo),
        "STUB_LABEL_DIR": str(repo),
        "STUB_NEW": NEW,
        "STUB_OLD": OLD,
        "STUB_FAKE_TOKEN": FAKE_TOKEN,
        "STUB_HOOKS": "0123456789ab",
        "KB_DEPLOY_PYTHON": str(bindir / "python-stub"),
        "KB_DEPLOY_WAIT": "1",
        "KB_DEPLOY_SETTLE": "0",
        "KB_DEPLOY_LOCK": str(tmp_path / "deploy.lock"),
    }
    return {"repo": repo, "env": env, "tmp": tmp_path}


def _run(rig, *args: str, script: Path | None = None, **knobs: str):
    env = rig["env"] | knobs
    script = script or rig["repo"] / "scripts" / "deploy.sh"
    proc = subprocess.run(
        [str(Path(env["PATH"]) / "bash"), str(script), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    log = Path(env["STUB_LOG"])
    return proc, log.read_text().splitlines() if log.exists() else []


def _changes(calls: list[str]) -> list[str]:
    """The calls that change anything: a restart, a build, an up, a pull."""
    return [
        c
        for c in calls
        if re.match(r"systemctl --user (re|try-re)?start", c)
        or re.match(r"docker (pull|compose .* (build|up))", c)
    ]


# --- the happy path ---------------------------------------------------------------


def test_the_script_parses_and_make_deploy_runs_only_it():
    subprocess.run(["bash", "-n", str(DEPLOY)], check=True)
    assert os.access(DEPLOY, os.X_OK)
    recipe = re.search(r"^deploy:.*\n((?:\t.*\n)+)", (REPO / "Makefile").read_text(), re.M)
    assert [ln.strip() for ln in recipe.group(1).splitlines()] == [
        "bash scripts/deploy.sh $(DEPLOY_FLAGS)"
    ]
    code = "\n".join(
        ln for ln in DEPLOY.read_text().splitlines() if not ln.lstrip().startswith("#")
    )
    assert "docker pull" not in code and "set -x" not in code


def test_a_deploy_names_the_installed_units_that_are_older_than_the_commit(rig):
    """Units are installed as copies. A changed one went on running the old command, and the
    deploy read as a success."""
    units, installed = rig["repo"] / "systemd", rig["tmp"] / ".config/systemd/user"
    units.mkdir()
    installed.mkdir(parents=True)
    for name in ("same.service", "changed.service", "changed.timer", "elsewhere.service"):
        (units / name).write_text(f"[Unit]\nDescription={name} new\n")
        (installed / name).write_text(f"[Unit]\nDescription={name} new\n")
    (installed / "elsewhere.service").unlink()  # this server never had it
    _git(rig["repo"], "add", "-A")
    _git(rig["repo"], "commit", "-q", "-m", "units")
    quiet, _ = _run(rig)
    assert quiet.returncode == 0 and "installed units differ" not in quiet.stdout, quiet.stderr

    for name in ("changed.service", "changed.timer"):
        (installed / name).write_text("[Unit]\nDescription=old\n")
    told, _ = _run(rig)
    assert told.returncode == 0
    (note,) = [ln for ln in told.stdout.splitlines() if "installed units differ" in ln]
    assert ": changed.service changed.timer." in note and "scripts/install_systemd.sh" in note


def test_a_deploy_names_a_unit_that_is_new_with_the_commit(rig):
    """The timer of a new version was in no server, and nothing said that it has to be installed."""
    units, installed = rig["repo"] / "systemd", rig["tmp"] / ".config/systemd/user"
    units.mkdir()
    installed.mkdir(parents=True)
    for name in ("kb-worker.service", "kb-later.timer"):
        (units / name).write_text(f"[Unit]\nDescription={name}\n")
    (installed / "kb-worker.service").write_text((units / "kb-worker.service").read_text())
    _git(rig["repo"], "add", "-A")
    _git(rig["repo"], "commit", "-q", "-m", "units")
    told, _ = _run(rig)
    assert told.returncode == 0
    (note,) = [ln for ln in told.stdout.splitlines() if "installed units differ" in ln]
    assert ": kb-later.timer (new). While" in note and "scripts/install_systemd.sh" in note


def test_a_deploy_builds_first_then_restarts_and_recreates_all_four_then_verifies(rig):
    proc, calls = _run(rig)
    assert proc.returncode == 0, proc.stderr
    compose = f"docker compose -p data-server -f {rig['repo']}/docker-compose.yml"
    assert _changes(calls) == [
        f"{compose} build kb-mcp kb-rest",
        "systemctl --user try-restart kb-worker.service",
        f"{compose} up -d --no-deps kb-mcp kb-mcp-public kb-rest kb-web",
    ]
    # every compose call names the live project and this compose file
    assert all(c.startswith(compose) for c in calls if c.startswith("docker compose"))
    # the job and nightly checks run again between the build and the restart
    build_at = calls.index(f"{compose} build kb-mcp kb-rest")
    restart_at = calls.index("systemctl --user try-restart kb-worker.service")
    between = calls[build_at:restart_at]
    assert any("kbcore.deploy_check" in c for c in between)
    assert any("ActiveState --value kb-consolidate.service" in c for c in between)
    curls = [c for c in calls if c.startswith("curl ")]
    assert {c.split()[-1] for c in curls} == {
        "http://127.0.0.1:8321/mcp",
        "http://127.0.0.1:8322/api/stats",
        "https://kb.example.test/mcp",
        "https://kb.example.test/.well-known/oauth-authorization-server",
        "https://api.example.test/api/stats",
        "https://web.example.test/",
    }
    local = [c for c in curls if "127.0.0.1" in c]
    assert all("Authorization: Bearer kbg_" in c for c in local)  # the DB-reaching probe
    assert all(" -L" not in c and "--max-time" in c for c in curls)
    assert len(curls) == 6  # a 401 answered first time is never retried
    assert "deployed" in proc.stdout and "kb_stats answers" in proc.stdout
    out = proc.stdout + proc.stderr
    assert FAKE_TOKEN not in out and "pw-0000" not in out  # the environment is never printed
    assert FAKE_TOKEN not in "\n".join(calls)


def test_a_symlinked_checkout_still_names_the_physical_tree(rig):
    link = rig["tmp"] / "kb-repo-link"
    link.symlink_to(rig["repo"])
    proc, calls = _run(rig, script=link / "scripts" / "deploy.sh")
    assert proc.returncode == 0, proc.stderr
    assert all(f"-f {rig['repo']}/docker-compose.yml" in c for c in calls if " compose " in c)


# --- a server without the public part -------------------------------------------------


def _ups(calls: list[str]) -> list[str]:
    return [c.split(" up -d --no-deps ")[1] for c in calls if " up -d --no-deps " in c]


def test_a_server_without_the_public_profile_is_deployed(rig):
    """docs/INSTALL.md steps 1 to 5: no oauth.env, no tunnel. Compose refused the whole `up`
    because of the one service that is switched off, at every update of such a server."""
    knobs = {"STUB_ENABLED": f"db {LOCAL}", "STUB_RUNNING": LOCAL, "STUB_NO_OAUTH_ENV": "1"}
    proc, calls = _run(rig, STUB_TUNNEL="", **knobs)
    assert proc.returncode == 0, proc.stderr
    assert _ups(calls) == [LOCAL]
    assert f"restarted; {LOCAL} on kb-app" in proc.stdout
    assert not any(
        "kb-mcp-public" in c for c in calls if " inspect -f {{.State.Running}} " not in c
    )

    # and when something is wrong, the way back names the same services
    proc, _ = _run(rig, STUB_TUNNEL="", STUB_TRACE_kb_web="1", **knobs)
    assert proc.returncode == 1
    assert proc.stderr.rstrip().endswith(f" up -d --no-deps {LOCAL}")


def test_a_service_that_runs_without_its_profile_is_deployed_too(rig):
    """COMPOSE_PROFILES can lose a name while the container goes on running: left out, it
    would stay on the old image without a word."""
    proc, calls = _run(rig, STUB_ENABLED=f"db {LOCAL}")
    assert proc.returncode == 0, proc.stderr
    assert _ups(calls) == [" ".join(APP)]
    assert "kb-mcp-public up on kb-app" in proc.stdout


def test_a_switched_on_service_that_is_down_is_started(rig):
    proc, calls = _run(rig, STUB_RUNNING="kb-mcp kb-rest")
    assert proc.returncode == 0, proc.stderr
    assert _ups(calls) == [" ".join(APP)]


# --- the preflight refuses, and touches nothing ----------------------------------------


@pytest.mark.parametrize(
    ("knobs", "why"),
    [
        ({"STUB_NIGHTLY": "activating"}, "kb-consolidate.service is activating"),
        ({"STUB_NIGHTLY": "deactivating"}, "kb-consolidate.service is deactivating"),
        ({"STUB_NIGHTLY": ""}, "kb-consolidate.service is unreadable"),
        ({"STUB_NIGHTLY_LOAD": "not-found"}, "kb-consolidate.service is inactive (not-found)"),
        ({"STUB_BACKUP": "active"}, "kb-backup.service is active"),
        ({"STUB_BACKUP_LOCAL": "activating"}, "kb-backup-local.service is activating"),
        ({"STUB_BOOT": "activating"}, "kb-consolidate-boot.service is activating"),
        ({"STUB_QUEUED": "42 kb-consolidate.service start waiting\n"}, "start job is queued"),
        ({"STUB_WORKER_WD": "/elsewhere"}, "is not the live tree"),
        ({"STUB_LABEL_DIR": "/elsewhere"}, "was started from /elsewhere"),
        ({"STUB_PROJECT": ""}, "no running kb-mcp"),
        ({"STUB_BAD_COMPOSE": "1"}, "cannot read docker-compose.yml"),
        ({"STUB_WORKER": "inactive"}, "kb-worker is inactive: someone stopped it"),
        ({"STUB_WORKER": ""}, "kb-worker is unreadable"),
        ({"STUB_UV_RC": "1"}, "does not match uv.lock"),
        ({"STUB_IMPORT_RC": "1"}, "cannot import the landed code"),
        (
            {
                "STUB_DB_RC": "1",
                "STUB_DB_OUT": "kb-worker is running on-demand job(s): deep_search 7",
            },
            "deep_search 7",
        ),
        (
            {"STUB_DB_RC": "1", "STUB_DB_OUT": "migration(s) not applied: 021_x; run make migrate"},
            "run make migrate",
        ),
        (
            {"STUB_DB_RC": "2", "STUB_DB_OUT": "deploy check failed: OperationalError"},
            "check failed",
        ),
    ],
)
def test_a_preflight_refusal_changes_nothing(rig, knobs, why):
    proc, calls = _run(rig, **knobs)
    assert proc.returncode == 2, proc.stderr
    assert why in proc.stderr and "nothing changed" in proc.stderr
    assert _changes(calls) == []


@pytest.mark.parametrize(("state", "load"), [("failed", "loaded"), ("inactive", "not-found")])
def test_a_failed_nightly_or_a_missing_boot_unit_does_not_block(rig, state, load):
    proc, _calls = _run(rig, STUB_NIGHTLY=state, STUB_BOOT_LOAD=load)
    assert proc.returncode == 0, proc.stderr


def test_the_tree_must_be_master_and_clean_where_the_image_and_the_nightly_read(rig):
    repo = rig["repo"]
    _git(repo, "checkout", "-q", "-b", "feature")
    proc, calls = _run(rig)
    assert proc.returncode == 2 and "HEAD is feature, not master" in proc.stderr
    _git(repo, "checkout", "-q", "master")
    (repo / "PLAN.md").write_text("edited\n")
    proc, _ = _run(rig)
    assert proc.returncode == 2 and "uncommitted changes to tracked files" in proc.stderr
    _git(repo, "checkout", "-q", "--", "PLAN.md")
    (repo / "src" / "kbcore" / "stray.py").write_text("x\n")
    proc, _ = _run(rig)
    assert proc.returncode == 2 and "untracked files under the build inputs" in proc.stderr
    (repo / "src" / "kbcore" / "stray.py").unlink()
    (repo / ".vscode").mkdir()
    (repo / ".vscode" / "settings.json").write_text("{}\n")  # outside the build inputs
    proc, calls = _run(rig)
    assert proc.returncode == 0, proc.stderr


def test_one_deploy_at_a_time(rig):
    lock = rig["env"]["KB_DEPLOY_LOCK"]
    holder = subprocess.Popen(["flock", lock, "sleep", "30"])
    try:
        for _ in range(50):  # wait until the holder owns the lock
            if subprocess.run(["flock", "-n", lock, "true"]).returncode:
                break
        proc, calls = _run(rig)
    finally:
        holder.kill()
    assert proc.returncode == 2 and "another deploy" in proc.stderr
    assert _changes(calls) == []


def test_the_hooks_are_signed_last_and_only_when_everything_is_live(rig):
    """Machines install by themselves what is signed here, so nothing is signed that the KB does
    not serve."""
    proc, calls = _run(rig)
    assert proc.returncode == 0 and "hooks: unchanged" in proc.stdout, proc.stderr
    signed = calls.index("python-stub -m kbcli.main hooks release --only 0123456789ab")
    assert not _changes(calls[signed:]) and "hook_release.releases" in calls[-1]

    for knob in ({"STUB_SIGN_RC": "1"}, {"STUB_HOOKS": ""}):
        failed, _ = _run(rig, **knob)
        assert failed.returncode == 1 and "NOT signed; everything else is live" in failed.stderr
        assert "Try again: make deploy" in failed.stderr
        assert "kb hooks release" not in failed.stderr, "it signs what lies here, live or not"

    (Path(rig["env"]["STUB_LOG"])).unlink()
    broken, calls = _run(rig, STUB_BAD_URL="kb.example.test/mcp", STUB_BAD_CODE="502")
    assert broken.returncode == 1 and not [c for c in calls if "kbcli.main" in c]
    assert "the session hooks were not signed" in broken.stderr


@pytest.mark.parametrize("newest", ["", "ba9876543210"])
def test_a_release_that_kb_rest_does_not_find_fails_the_deploy(rig, newest):
    """It reads another folder than the one that the release went to: no machine would get it."""
    proc, _ = _run(rig, STUB_NEWEST=newest)
    assert proc.returncode == 1 and "KB_HOOK_RELEASES" in proc.stderr


def test_dry_run_reads_only_and_says_what_it_would_do(rig):
    proc, calls = _run(rig, "--dry-run")
    assert proc.returncode == 0 and "[dry-run] would build" in proc.stdout
    assert _changes(calls) == []
    proc, _ = _run(rig, "--dry-run", STUB_NIGHTLY="activating")
    assert proc.returncode == 2 and "activating" in proc.stderr


def test_an_unknown_flag_is_refused_before_any_work(rig):
    proc, calls = _run(rig, "--force")
    assert proc.returncode == 2 and calls == []


# --- the build ------------------------------------------------------------------------


def test_a_failed_build_changes_nothing_live(rig):
    proc, calls = _run(rig, STUB_BUILD_FAIL="always", STUB_BUILD_FAIL_MSG="ERROR: no space")
    assert proc.returncode == 1 and "nothing live changed" in proc.stderr
    assert sum(" build kb-mcp kb-rest" in c for c in calls) == 1  # only DNS earns a retry
    assert not any("try-restart" in c or " up " in c for c in calls)
    assert "docker tag" not in proc.stderr  # no rollback to suggest: nothing was touched


def test_a_registry_dns_failure_is_retried_once_with_the_legacy_builder(rig):
    msg = "ERROR: lookup ghcr.io on 127.0.0.1:53: read udp: i/o timeout"
    proc, calls = _run(rig, STUB_BUILD_FAIL="buildkit", STUB_BUILD_FAIL_MSG=msg)
    assert proc.returncode == 0, proc.stderr
    assert sum(" build kb-mcp kb-rest" in c for c in calls) == 2
    assert "retrying with the legacy builder" in proc.stdout


def test_the_job_check_is_asked_again_after_the_build(rig):
    proc, calls = _run(rig, STUB_DB_RC_2="1", STUB_DB_OUT="kb-worker is running on-demand job(s)")
    assert proc.returncode == 2
    assert any(" build " in c for c in calls)
    assert not any("try-restart" in c or " up " in c for c in calls)


# --- verification ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("knobs", "why"),
    [
        ({"STUB_NO_READY": "1"}, "did not log 'watching inbox'"),
        ({"STUB_PID_CHANGES": "1"}, "kb-worker is restarting"),
        (
            {"STUB_WORKER_STARTUP": "Traceback (most recent call last):\n"},
            "Traceback while starting",
        ),
    ],
)
def test_a_worker_failure_exits_one_without_a_container_rollback(rig, knobs, why):
    proc, _calls = _run(rig, **knobs)
    assert proc.returncode == 1
    assert why in proc.stderr
    assert "docker tag" not in proc.stderr  # the containers are not at fault
    assert "kb-web up on kb-app" in proc.stdout  # every other check still ran


@pytest.mark.parametrize(
    ("knobs", "why"),
    [
        ({"STUB_STALE_kb_web": "1"}, "kb-web runs"),
        ({"STUB_RESTARTS_kb_rest": "2"}, "kb-rest is not running cleanly"),
        ({"STUB_TRACE_kb_mcp_public": "1"}, "kb-mcp-public logged a Traceback while starting"),
        ({"STUB_BAD_URL": "127.0.0.1:8321", "STUB_BAD_CODE": "503"}, "cannot reach kb-db"),
        ({"STUB_OWNER": "401"}, "owner's /api/stats answered '401'"),
        ({"STUB_BAD_URL": "kb.example.test/mcp", "STUB_BAD_CODE": "200"}, "/mcp answered 200"),
    ],
)
def test_a_container_failure_exits_one_with_the_way_back(rig, knobs, why):
    proc, _calls = _run(rig, **knobs)
    assert proc.returncode == 1
    assert why in proc.stderr
    # the way back is the image the containers ran, read from them before the build
    assert f"docker tag {OLD} kb-app:latest && docker compose -p data-server" in proc.stderr


def test_the_way_back_is_the_image_the_containers_ran_not_the_tag(rig):
    """An earlier refused build can leave kb-app:latest ahead of the containers: the way
    back must name what they RAN (read from kb-mcp), never what the tag said."""
    moved = "sha256:" + "c" * 64
    proc, _calls = _run(rig, STUB_TAG_BEFORE=moved, STUB_TRACE_kb_web="1")
    assert proc.returncode == 1
    assert f"docker tag {OLD} kb-app:latest" in proc.stderr
    assert moved not in proc.stderr


def test_every_failure_is_reported_not_just_the_first(rig):
    knobs = {"STUB_TRACE_kb_web": "1", "STUB_BAD_URL": "api.example.test", "STUB_BAD_CODE": "200"}
    proc, _calls = _run(rig, **knobs)
    assert proc.returncode == 1
    assert "kb-web logged a Traceback while starting" in proc.stderr
    assert "public /api/stats answered 200" in proc.stderr


def test_an_error_the_worker_handles_after_starting_is_a_note(rig):
    proc, _calls = _run(rig, STUB_WORKER_LOG="Traceback (most recent call last): a job failed\n")
    assert proc.returncode == 0, proc.stderr
    assert "NOTE: kb-worker handled 1 error(s)" in proc.stdout


def test_a_failed_worker_is_reset_and_restarted(rig):
    proc, calls = _run(rig, STUB_WORKER="failed")
    assert "systemctl --user reset-failed kb-worker.service" in calls
    assert "systemctl --user restart kb-worker.service" in calls
    assert "systemctl --user try-restart kb-worker.service" not in calls


def test_a_refusal_after_the_build_puts_the_tag_back(rig):
    proc, calls = _run(rig, STUB_DB_RC_2="1", STUB_DB_OUT="kb-worker is running on-demand job(s)")
    assert proc.returncode == 2
    assert f"docker tag {OLD} kb-app:latest" in calls
    assert "nothing changed" in proc.stderr and "put back" in proc.stderr


def test_a_kept_container_is_judged_by_running_alone(rig):
    proc, _calls = _run(rig, STUB_SAME_IMAGE="1", STUB_RESTARTS_kb_web="3")
    assert proc.returncode == 0, proc.stderr  # its restart count is history, not this deploy


def test_a_symlinked_working_directory_still_matches(rig):
    link = rig["tmp"] / "kb-repo"
    link.symlink_to(rig["repo"])  # production: WorkingDirectory=%h/kb/repo, a symlink
    proc, _calls = _run(rig, STUB_WORKER_WD=str(link), STUB_LABEL_DIR=str(link))
    assert proc.returncode == 0, proc.stderr


def test_a_4xx_is_never_retried(rig):
    proc, calls = _run(
        rig, STUB_BAD_URL="web.example.test", STUB_BAD_CODE="404", KB_DEPLOY_WAIT="5"
    )
    assert proc.returncode == 1
    assert sum("web.example.test" in c for c in calls if c.startswith("curl ")) == 1


def test_a_client_traceback_after_startup_is_not_the_deploys(rig):
    proc, _calls = _run(rig)  # every stub log carries one after 'Uvicorn running on'
    assert proc.returncode == 0, proc.stderr


def test_a_stopped_tunnel_is_the_kill_switch_never_started(rig):
    proc, calls = _run(rig, STUB_TUNNEL="false")
    assert proc.returncode == 0, proc.stderr
    assert "public endpoints not checked" in proc.stdout
    assert not any("example.test" in c for c in calls)
    assert not any("cloudflared" in c and "inspect" not in c for c in calls)


def test_an_unchanged_image_keeps_its_containers(rig):
    proc, _calls = _run(rig, STUB_SAME_IMAGE="1")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.count("kept (its image did not change)") == 4


def test_the_rig_fails_closed(rig):
    """A stub that meets an argv (or URL) it does not know exits 99 instead of answering."""
    bindir = Path(rig["env"]["PATH"])
    for stub in ("systemctl", "docker", "journalctl", "curl", "uv", "python-stub"):
        proc = subprocess.run(
            [str(bindir / stub), "--surprise", "https://nowhere.example.test/x"],
            env=rig["env"],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 99, stub
    assert {p.name for p in bindir.iterdir()} == {*REAL_TOOLS, "systemctl", "docker",
        "journalctl", "curl", "uv", "python-stub"}  # fmt: skip


# --- kbcore.deploy_check (real DB, kb_test) ------------------------------------------------


def test_the_job_check_tells_a_live_job_from_an_orphan(kb):
    from datetime import UTC, datetime, timedelta

    from kbcore import deploy_check, jobs

    assert deploy_check.verdict(0) == (0, "no job in flight, schema current")
    req, _ = jobs.request_consolidation("test")
    job = jobs.enqueue_deep_search("why?", requested_by="test")
    assert deploy_check.verdict(0)[0] == 0  # pending: the restarted worker claims them
    assert jobs.claim_pending_consolidation() == req
    claimed = jobs.claim_pending_deep_search()
    assert claimed["id"] == job
    before = (datetime.now(UTC) - timedelta(hours=1)).timestamp()
    code, line = deploy_check.verdict(before)  # claimed by the LIVE worker
    assert code == 1 and f"consolidation {req}" in line and f"deep_search {job}" in line
    assert "why?" not in line  # ids only: a question can be client content
    after = (datetime.now(UTC) + timedelta(hours=1)).timestamp()
    code, line = deploy_check.verdict(after)  # claimed before this worker started: orphans
    assert code == 0 and "orphaned" in line and f"deep_search {job}" in line
    assert deploy_check.verdict(0)[0] == 0  # no live worker: every running row is an orphan


def test_a_pending_migration_refuses(kb, monkeypatch):
    from kbcore import deploy_check, migrate

    assert migrate.pending() == []  # the test schema is fully migrated
    monkeypatch.setattr(migrate, "pending", lambda: ["099_future"])
    code, line = deploy_check.verdict(0)
    assert code == 1 and "099_future" in line and "make migrate" in line


def test_a_failed_check_refuses(monkeypatch, capsys):
    from kbcore import deploy_check

    def broken(_start):
        raise RuntimeError("db down")

    monkeypatch.setattr(deploy_check, "verdict", broken)
    assert deploy_check.main(["0"]) == 2
    assert "deploy check failed: RuntimeError" in capsys.readouterr().out
