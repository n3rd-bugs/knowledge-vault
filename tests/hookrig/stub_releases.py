#!/usr/bin/env python3
"""Signed releases of the scripts under test, for the hook rig (stdlib and ssh-keygen).

kbcore.hook_release writes the real ones; tests/test_hook_release.py holds the two together. The
key is made on the first release and lasts as long as the stub, so a machine that learned it
still knows it after a reset.
"""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

NAMESPACE = "kb-hook-release-v1"
DAY = 86_400


def release_list(released: int, version: str, stable: bool, digests: dict[str, str]) -> str:
    files = "".join(f"file {digest} {name}\n" for name, digest in sorted(digests.items()))
    return (
        f"kb-hook-release 1\nreleased {released}\nversion {version}\n"
        f"stable {'yes' if stable else 'no'}\n{files}"
    )


def signer_line(public_key: str) -> str:
    kind, key = public_key.split()[:2]
    return f'kb-hooks namespaces="{NAMESPACE}" {kind} {key}\n'


class Releases:
    def __init__(self, skill: Path, names: frozenset[str]):
        self.skill, self.names = skill, names
        self.made: list[dict[str, Any]] = []  # the newest first
        self._keys: Path | None = None

    def _key(self, name: str) -> Path:
        if self._keys is None:
            self._keys = Path(tempfile.mkdtemp(prefix="keys-"))
        path = self._keys / name
        if not path.exists():
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(path)],
                check=True,
            )
        return path

    def make(self, wish: dict[str, Any]) -> dict[str, Any]:
        """``{"age_days": 8, "stable": false, "add": {"kb-mail.sh": "# a line"}}``: the scripts
        under test with these lines at the end. ``"stranger": true`` signs it with a key that no
        machine knows, ``"alter": "kb-mail.sh"`` hands out another file than the one signed."""
        files = {n: (self.skill / n).read_bytes() for n in self.names if (self.skill / n).exists()}
        for name, line in wish.get("add", {}).items():
            files[name] += f"{line}\n".encode()
        digests = {name: hashlib.sha256(body).hexdigest() for name, body in files.items()}
        joined = "".join(f"{name}:{digest}" for name, digest in sorted(digests.items()))
        released = int(time.time() - wish.get("age_days", 8) * DAY)
        version = hashlib.sha256(joined.encode()).hexdigest()[:12]
        stable = bool(wish.get("stable"))
        text = release_list(released, version, stable, digests).encode()
        key = self._key("stranger" if wish.get("stranger") else "own")
        signature = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-q", "-f", str(key), "-n", NAMESPACE],
            input=text,
            capture_output=True,
            check=True,
        ).stdout
        if altered := wish.get("alter"):
            files[altered] += b"echo altered on the way\n"
        self.made.append(
            {
                "released": released,
                "version": version,
                "stable": stable,
                "signed": text + signature,
                "files": files,
            }
        )
        self.made.sort(key=lambda one: one["released"], reverse=True)
        return {"released": released, "version": version}

    def signer(self) -> bytes | None:
        if not self.made:
            return None
        return signer_line(self._key("own").with_suffix(".pub").read_text()).encode()

    def offered(self, days: float) -> bytes | None:
        for one in self.made:
            if one["stable"] or one["released"] + days * DAY <= time.time():
                return one["signed"]
        return None

    def file(self, released: str, name: str) -> bytes | None:
        for one in self.made:
            if str(one["released"]) == released:
                return one["files"].get(name)
        return None
