"""Settings bundle streams only configured files and reports missing stores."""

import io
import os
import subprocess
import tarfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/settings_bundle.py"


def run_bundle(tmp_path: Path, paths: str, docker_ok: bool = True):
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
    env["KB_SETTINGS_BACKUP_PATHS"] = paths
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


def test_bundle_rejects_escaping_paths(tmp_path):
    for path in ("/absolute", "eval/../outside"):
        result, sidecar = run_bundle(tmp_path, path)
        assert result.returncode == 1 and not sidecar.exists()


def test_unreadable_container_is_partial(tmp_path):
    result, sidecar = run_bundle(tmp_path, "store", docker_ok=False)
    assert result.returncode == 2 and b"WARNING" in result.stderr
    assert "store" in sidecar.read_text()
