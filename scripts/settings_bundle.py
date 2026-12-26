#!/usr/bin/env python3
"""Stream allowlisted settings and container tar archives to stdout."""

import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

DEFAULT = (
    ".env oauth.env cloudflared.env ntfy.env "
    "eval/golden.yaml eval/golden.proposed.yaml eval/EPOCHS.md"
)
# Always in it, also with a list from .env that is older than this file: every machine knows the
# key that signs the hooks, and takes updates from no other.
ALWAYS = "hook-release.key"
SIGNER = "signer"
PROGRAM = "master.bundle"


def paths(root: Path = Path(".")) -> list[str]:
    values = os.environ.get("KB_SETTINGS_BACKUP_PATHS", DEFAULT).split()
    values += [] if ALWAYS in values else [ALWAYS]
    for value in values:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or value.startswith("-") or value in (".", ""):
            raise ValueError("invalid settings backup path")
    if key := os.environ.get("KB_HOOK_SIGNING_KEY"):
        signer = Path(key)
        if (
            signer.is_absolute()
            or key.startswith("~")
            or ".." in signer.parts
            or not (root / signer).resolve().is_relative_to(root.resolve())
            or (root / signer).is_dir()
        ):
            print("settings backup: KB_HOOK_SIGNING_KEY is not in the bundle", file=sys.stderr)
            values = [name for name in values if Path(name) != signer]
        elif str(signer) not in values:
            values.append(str(signer))
    return values


def runs(profile: str) -> bool:
    """Whether .env switches this container on. Only then is a store that cannot be read
    missing; without the setting, as in a run by hand, it is expected."""
    on = os.environ.get("COMPOSE_PROFILES", "*").split(",")
    return not {"*", profile}.isdisjoint(name.strip() for name in on)


def add_program(root: Path, folder: Path, members: list[tuple[str, int]]) -> None:
    # Git needs to finish before tar can give the size. Keep the file on the backup disk.
    with tempfile.TemporaryFile(dir=folder) as bundle:
        subprocess.run(
            ["git", "-C", str(root), "--git-dir=.git", "bundle", "create", "-", "master"],
            stdout=bundle,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        info = tarfile.TarInfo(PROGRAM)
        info.size = bundle.tell()
        info.mode = 0o600
        bundle.seek(0)
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
            archive.addfile(info, bundle)
        members.append((info.name, info.size))


def main() -> int:
    root, sidecar = Path(sys.argv[1]), Path(sys.argv[2])
    try:
        names = paths(root)
    except ValueError as exc:
        print(f"settings backup: {exc}", file=sys.stderr)
        return 1
    partial = False
    members = []
    present = [name for name in names if (root / name).exists()]
    # Each input is itself a tar. Append its bytes directly; GNU tar -i reads
    # past the end markers when restoring the resulting concatenated stream.
    commands = []
    if present:
        commands.append(
            (
                [
                    "tar",
                    "--ignore-failed-read",
                    "--dereference",
                    "-C",
                    str(root),
                    "-cf",
                    "-",
                    "--",
                    *present,
                ],
                False,
                "host settings",
            )
        )
    releases = root / Path(os.environ.get("KB_HOOK_RELEASES") or "~/kb/hook-releases").expanduser()
    if (releases / SIGNER).is_file():
        commands.append((["tar", "-C", str(releases), "-cf", "-", SIGNER], False, SIGNER))
    for container, path, optional in (
        ("kb-ntfy", "/var/lib/ntfy/user.db", not runs("ntfy")),
        ("kb-ntfy", "/var/lib/ntfy/user.db-wal", True),
        ("kb-mcp-public", "/home/app/.local/share/fastmcp", not runs("public")),
    ):
        commands.append(
            (["docker", "cp", f"{container}:{path}", "-"], optional, f"{container}:{path}")
        )
    for command, optional, label in commands:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdout is not None

        # Parse while forwarding every byte, including end padding, without a
        # plaintext temporary file. Container members retain docker cp names.
        class Forward:
            def __init__(self, stream):
                self.stream = stream

            def read(self, size: int = -1) -> bytes:
                data = self.stream.read(size)
                sys.stdout.buffer.write(data)
                return data

        malformed = False
        try:
            with tarfile.open(fileobj=Forward(proc.stdout), mode="r|*") as archive:
                for member in archive:
                    members.append((member.name.removeprefix("./").rstrip("/"), member.size))
            while chunk := proc.stdout.read(65536):
                sys.stdout.buffer.write(chunk)
        except (tarfile.TarError, OSError):
            malformed = True
        proc.stdout.close()
        code = proc.wait()
        if code or malformed:
            if not optional:
                partial = True
                print(f"settings backup: WARNING — could not read {label}", file=sys.stderr)
    try:
        add_program(root, sidecar.parent, members)
    except (OSError, subprocess.CalledProcessError):
        print("settings backup: WARNING — could not pack master", file=sys.stderr)
    listed = {name for name, _ in members}
    for name in present:
        if str(PurePosixPath(name)) not in listed:
            partial = True
            print(f"settings backup: WARNING — could not read {name}", file=sys.stderr)
    with sidecar.open("w", encoding="utf-8") as out:
        for name, size in members:
            out.write(f"{size}\t{name}\n")
    return 2 if partial else 0


if __name__ == "__main__":
    sys.exit(main())
