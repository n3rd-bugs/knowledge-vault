"""Settings bundle streams only configured files and reports missing stores."""

import io
import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest

from tests.trial_rig import git

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/settings_bundle.py"


def run_bundle(tmp_path: Path, paths: str, docker_ok: bool = True, **more: str):
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    docker = bindir / "docker"
    docker.write_text(
        "#!/bin/sh\n" + ('tar -cf - -C "$FAKE_ROOT" store\n' if docker_ok else "exit 1\n")
    )
    docker.chmod(0o755)
    (root / "store").write_text("invented\n")
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_ROOT=str(root))
    env.update(more, KB_SETTINGS_BACKUP_PATHS=paths, HOME=str(tmp_path))
    sidecar = tmp_path / "bundle.members"
    result = subprocess.run(
        ["python3", str(SCRIPT), str(root), str(sidecar)], env=env, capture_output=True
    )
    return result, sidecar


def test_bundle_lists_present_files_and_omits_optional(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "invented.txt").write_text("invented\n")
    result, sidecar = run_bundle(tmp_path, "invented.txt absent.txt")
    assert result.returncode == 0
    assert "invented.txt" in sidecar.read_text() and "absent.txt" not in sidecar.read_text()
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r|") as archive:
        assert "invented.txt" in archive.getnames()


def test_the_key_that_signs_the_hooks_is_always_in_it(tmp_path):
    """Without that key no machine takes an update any more, and a list of paths in .env may be
    older than the key."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "hook-release.key").write_text("invented\n")
    releases = tmp_path / "releases"
    releases.mkdir()
    (releases / "signer").write_text("public line\n")
    result, sidecar = run_bundle(tmp_path, "absent.txt", KB_HOOK_RELEASES=str(releases))
    assert result.returncode == 0 and "hook-release.key" in sidecar.read_text()
    assert "\tsigner\n" in sidecar.read_text()
    with tarfile.open(fileobj=io.BytesIO(result.stdout), ignore_zeros=True) as archive:
        assert archive.extractfile("signer").read() == b"public line\n"


def test_the_settings_hold_master_including_commits_that_were_never_pushed(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "master")
    git(root, "commit", "--allow-empty", "-m", "acme")
    result, sidecar = run_bundle(tmp_path, "store")
    assert result.returncode == 0 and "\tmaster.bundle\n" in sidecar.read_text()
    assert {p.name for p in tmp_path.iterdir()} == {"bin", "repo", sidecar.name}
    bundle = tmp_path / "master.bundle"
    with tarfile.open(fileobj=io.BytesIO(result.stdout), ignore_zeros=True) as archive:
        bundle.write_bytes(archive.extractfile(bundle.name).read())
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-b", "master")
    git(checkout, "fetch", str(bundle), "master")
    git(checkout, "merge", "--ff-only", "FETCH_HEAD")
    assert git(checkout, "rev-parse", "HEAD") == git(root, "rev-parse", "master")
    git(root, "branch", "-m", "other")
    result, sidecar = run_bundle(tmp_path, "store")
    assert result.returncode == 0 and b"WARNING" in result.stderr
    assert "\tstore\n" in sidecar.read_text() and "master.bundle" not in sidecar.read_text()


@pytest.mark.parametrize("key", ["keys/agent.key", "../outside.key", "absolute", "link.key"])
def test_the_configured_signing_key_must_be_relative_and_inside_the_repo(tmp_path, key):
    root = tmp_path / "repo"
    (root / "keys").mkdir(parents=True)
    (root / "keys/agent.key").write_text("invented")
    (tmp_path / "outside.key").write_text("outside")
    (root / "link.key").symlink_to(tmp_path / "outside.key")
    if key == "absolute":
        key = str(root / "keys/agent.key")
    result, sidecar = run_bundle(tmp_path, ".env", KB_HOOK_SIGNING_KEY=key)
    assert result.returncode == 0
    assert ("keys/agent.key" in sidecar.read_text()) == (key == "keys/agent.key")
    assert b"outside" not in result.stdout
    assert (b"KB_HOOK_SIGNING_KEY" in result.stderr) == (key != "keys/agent.key")


def test_bundle_rejects_escaping_paths(tmp_path):
    for path in ("/absolute", "eval/../outside"):
        result, sidecar = run_bundle(tmp_path, path)
        assert result.returncode == 1 and not sidecar.exists()


def test_unreadable_container_is_partial(tmp_path):
    result, sidecar = run_bundle(tmp_path, "store", docker_ok=False)
    assert result.returncode == 2 and b"WARNING" in result.stderr
    assert "store" in sidecar.read_text()


@pytest.mark.parametrize(
    ("profiles", "partial"),
    [("", False), ("public,ntfy", True), ("ntfy", True), ("public", True), ("*", True)],
)
def test_a_store_of_a_container_that_is_switched_off_is_not_missing(tmp_path, profiles, partial):
    """A server without these containers read "settings partial" after every backup, and that
    now makes the morning push a KB ALERT."""
    result, _ = run_bundle(tmp_path, "store", docker_ok=False, COMPOSE_PROFILES=profiles)
    assert result.returncode == (2 if partial else 0)


def test_the_guides_command_restores_every_part_of_the_bundle(tmp_path):
    """The bundle is several tar archives, one behind the other. Without -i, tar stops at the
    end of the first one without an error: no ntfy users, and everybody signs in again."""
    guide = (ROOT / "docs/INSTALL.md").read_text()
    commands = re.findall(r"age -d .*kb-secrets.*\| tar (-\S+) - -C", guide)
    assert commands, "the guide says how to unpack the settings copy"
    files = {"repo/.env": "KB_X=1", "repo/oauth.env": "Y=2", "repo/eval/golden.yaml": "[]"}
    stores = {"ntfy/user.db": "users", "ntfy/user.db-wal": "log", "mcp/fastmcp/a/b.json": "{}"}
    for name, text in {**files, **stores}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    (tmp_path / "bin").mkdir()
    docker = tmp_path / "bin/docker"
    # `docker cp CONTAINER:PATH -` writes a tar whose names start at the last part of PATH.
    docker.write_text(
        '#!/bin/sh\ncase "$2" in\n'
        f"kb-ntfy:/var/lib/ntfy/*) exec tar -C {tmp_path}/ntfy -cf - ${{2##*/}};;\n"
        f"kb-mcp-public:/home/app/.local/share/*) exec tar -C {tmp_path}/mcp -cf - ${{2##*/}};;\n"
        "esac\nexit 9\n"
    )
    docker.chmod(0o755)
    env = dict(os.environ, PATH=f"{docker.parent}:{os.environ['PATH']}", HOME=str(tmp_path))
    env["KB_SETTINGS_BACKUP_PATHS"] = ".env oauth.env eval/golden.yaml absent.env"
    made = subprocess.run(
        ["python3", str(SCRIPT), str(tmp_path / "repo"), str(tmp_path / "members")],
        env=env,
        capture_output=True,
        check=True,
    )
    want = {name.split("/", 1)[1]: text for name, text in {**files, **stores}.items()}
    for n, options in enumerate(commands):
        there = tmp_path / f"restored{n}"
        there.mkdir()
        subprocess.run(["tar", options, "-", "-C", str(there)], input=made.stdout, check=True)
        got = {str(p.relative_to(there)): p.read_text() for p in there.rglob("*") if p.is_file()}
        assert got == want, f"tar {options}"
