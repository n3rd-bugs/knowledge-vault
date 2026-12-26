"""kbcore.hook_release — signed releases of the session hooks (PLAN.md §7.2).

`make deploy` copies the hook files that it rolled out into a folder of their own,
``KB_HOOK_RELEASES/<second>/``, and signs the list of their digests with a key that only this
server has: no container can read it. kb-rest hands the folder out as it is. So a machine that
checks the signature (update.sh, with the public key it learned when it was set up) is safe from
whatever could change a file on the way: the tunnel, the network, a container.

A release is never changed. Its name is the second in which it was made, which is also its order
and its age: a machine installs none that is older than the one it has, and by itself only one
that is :data:`WAIT_DAYS` old. So a bad one can still be withdrawn before it reaches anybody, and
``stable`` lets a good one go out at once.

A newer release holds no older one back: with a deploy every few days no machine would ever get
one. Only a release that goes back to earlier files does (``taken_back``).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from itertools import takewhile
from pathlib import Path

from kbcore import scope, setup_manifest
from kbcore.config import settings
from kbcore.errors import InvalidOperation

DAY = 86_400
WAIT_DAYS = 7
IDENTITY = "kb-hooks"  # what ssh-keygen calls the signer
NAMESPACE = "kb-hook-release-v1"  # a signature for anything else is none for this
SIGNED = "release"  # in a release's folder: the list and its signature
SIGNER = "signer"  # beside the folders: the public key, as a line for ssh-keygen
WITHDRAWN = "withdrawn"

# update.sh takes nothing that differs from this by a single character. The names of the files
# among it: a script that is called otherwise can never reach a machine (publish).
_LIST = re.compile(
    r"kb-hook-release 1\n"
    r"released ([1-9][0-9]{9})\n"
    r"version ([0-9a-f]{12})\n"
    r"stable (yes|no)\n"
    r"((?:file [0-9a-f]{64} [a-z][a-z0-9-]*\.sh\n)+)"
    r"-----BEGIN SSH SIGNATURE-----\n"
)


@dataclass(frozen=True)
class Release:
    released: int  # seconds since 1970
    version: str  # what a machine reports as its hook_version
    stable: bool
    files: dict[str, str]  # name -> SHA-256
    withdrawn: bool = False
    taken_back: bool = False  # a later release went back to the files from before this one

    @property
    def folder(self) -> Path:
        return _root() / str(self.released)

    @property
    def due(self) -> int:
        """When machines that wait the usual time get it."""
        return self.released + (0 if self.stable else WAIT_DAYS) * DAY

    def is_due(self, days: int, now: float) -> bool:
        return self.stable or self.released + days * DAY <= now


def releases() -> list[Release]:
    """Every release, the newest first."""
    found = []
    for folder in _root().glob("[1-9]*"):
        signed = folder / SIGNED
        if not signed.is_file():
            continue
        match = _LIST.match(signed.read_text(encoding="ascii", errors="replace"))
        if match and match[1] == folder.name:
            files = [line.split() for line in match[4].splitlines()]
            found.append(
                Release(
                    released=int(match[1]),
                    version=match[2],
                    stable=match[3] == "yes",
                    files={name: digest for _, digest, name in files},
                    withdrawn=(folder / WITHDRAWN).exists(),
                )
            )
    found.sort(key=lambda release: release.released, reverse=True)
    versions = [release.version for release in found]
    for oldest, version in enumerate(versions):
        # What lies between two releases of the same version was undone by the newer one.
        for n in range(versions.index(version) + 1, oldest):
            if versions[n] != version:
                found[n] = replace(found[n], taken_back=True)
    return found


def offered(days: int = WAIT_DAYS, now: float | None = None) -> Release | None:
    """The newest release that is at least ``days`` old or stable, for a machine to install."""
    now = time.time() if now is None else now
    return next((r for r in _going_out() if r.is_due(days, now)), None)


def waiting(now: float | None = None) -> list[Release]:
    """What machines do not get yet but will, the newest first."""
    now = time.time() if now is None else now
    return list(takewhile(lambda r: not r.is_due(WAIT_DAYS, now), _going_out()))


def arriving(now: float | None = None, days: int = 2) -> list[Release]:
    """What the machines in use do not all have yet, the newest first: what waits, and the release
    that they get now, until it has been due for ``days``, the time to install it."""
    now = time.time() if now is None else now
    found, offer = waiting(now), offered(now=now)
    if offer and offer.due + days * DAY > now:
        found.append(offer)
    return found


def _going_out() -> list[Release]:
    return [r for r in releases() if not (r.withdrawn or r.taken_back)]


def current_versions(now: float | None = None, days: int = 2) -> set[str]:
    """The hook versions that a machine may have now without being behind: what the KB serves, and
    every release down to the newest that has been due for ``days``, the time to install it."""
    now = time.time() if now is None else now
    found = {setup_manifest.version()}
    for release in releases():
        if not release.withdrawn:
            found.add(release.version)
            if not release.taken_back and release.due + days * DAY <= now:
                break
    return found


def unsigned() -> bool:
    """Whether the newest release holds other hook files than this checkout, or none was made yet.
    New machines get these files, and the others stay where they are."""
    newest = next(iter(releases()), None)
    return newest.version != setup_manifest.version() if newest else _root().is_dir()


def signed_list(release: Release) -> bytes:
    """The list of a release and its signature, byte for byte as they were signed."""
    return (release.folder / SIGNED).read_bytes()


def signed_file(released: int, name: str) -> bytes | None:
    """One file of a release that was not withdrawn."""
    for release in releases():
        if release.released == released and name in release.files and not release.withdrawn:
            return (release.folder / name).read_bytes()
    return None


def signer() -> str | None:
    """The public key, as the line of ssh-keygen's ``allowed_signers``; None: nothing is signed."""
    path = _root() / SIGNER
    return path.read_text(encoding="ascii") if path.is_file() else None


def publish(stable: bool = False, only: str | None = None) -> Release | None:
    """Sign the hook files of this checkout as a new release. None: the newest release holds the
    same files already. Then only ``stable`` makes a new one: it goes out at once, also after the
    files were withdrawn. ``only`` is the version that went live: anything else is not signed."""
    scope.require_owner("signing a hook release")
    manifest = setup_manifest.manifest()
    if only and manifest["version"] != only:
        raise InvalidOperation(
            f"the hook files here are version {manifest['version']}, and what went live is {only}"
        )
    if missing := setup_manifest.SETUP_SCRIPTS - manifest["files"].keys():
        raise InvalidOperation(f"these hook files are missing: {', '.join(sorted(missing))}")
    newest = next(iter(releases()), None)
    if newest and newest.version == manifest["version"]:
        if not stable or (newest.stable and not newest.withdrawn):
            return None
    signer_line = _signer_line()
    release = Release(
        released=max(int(time.time()), newest.released + 1 if newest else 0),
        version=manifest["version"],
        stable=stable,
        files=manifest["files"],
    )
    # A reader never sees half a release: only a name that is all digits counts as one.
    draft = Path(tempfile.mkdtemp(prefix=".new-", dir=_root()))
    try:
        draft.chmod(0o755)
        for name, digest in release.files.items():
            shutil.copyfile(setup_manifest.SETUP_ASSETS / name, draft / name)
            if hashlib.sha256((draft / name).read_bytes()).hexdigest() != digest:
                raise InvalidOperation(f"{name} changed while it was being signed; try again")
        text = _list(release).encode()
        signed = text + _sign(text, signer_line)
        if not _LIST.match(signed.decode("ascii", errors="replace")):
            raise InvalidOperation(
                "machines would refuse this list. A script is called something.sh, in small "
                f"letters, digits and hyphens: {', '.join(sorted(release.files))}"
            )
        (draft / SIGNED).write_bytes(signed)
        draft.rename(release.folder)
    except BaseException:
        shutil.rmtree(draft, ignore_errors=True)
        raise
    return release


def withdraw(released: int) -> Release:
    """Offer a release to nobody any more. A machine that has installed it keeps it until the next
    one."""
    scope.require_owner("withdrawing a hook release")
    for release in releases():
        if release.released == released:
            (release.folder / WITHDRAWN).touch()
            return release
    raise InvalidOperation(f"there is no hook release {released}")


def _root() -> Path:
    return settings.kb_hook_releases.expanduser()


def _list(release: Release) -> str:
    files = "".join(f"file {digest} {name}\n" for name, digest in sorted(release.files.items()))
    return (
        f"kb-hook-release 1\nreleased {release.released}\nversion {release.version}\n"
        f"stable {'yes' if release.stable else 'no'}\n{files}"
    )


def _signing_key() -> Path:
    """Where the key lies. A relative path counts from the repository, as the backup takes it."""
    return Path(__file__).resolve().parents[2] / settings.kb_hook_signing_key.expanduser()


def _signer_line() -> str:
    """The key to sign with, made on the first release. Machines keep the public half that they
    learned, so another key would shut every one of them out: that is never done in passing."""
    key, known = _signing_key(), signer()
    _root().mkdir(parents=True, exist_ok=True)
    _keep_out_of_git(key)
    if not key.exists():
        if known:
            raise InvalidOperation(
                f"the machines know a signing key that is not at {key}: bring it back from the "
                "copy of the settings (docs/INSTALL.md)"
            )
        _ssh_keygen("-q", "-t", "ed25519", "-N", "", "-C", IDENTITY, "-f", str(key))
        # SIGNER is the one copy of the public half: ssh-keygen would trust one that lies here.
        Path(f"{key}.pub").unlink(missing_ok=True)
    kind, public = _ssh_keygen("-y", "-f", str(key)).decode().split()[:2]
    line = f'{IDENTITY} namespaces="{NAMESPACE}" {kind} {public}\n'
    if known and known != line:
        raise InvalidOperation(
            f"{key} is not the key that the machines know ({_root() / SIGNER}). To change it on "
            "purpose, delete everything in that folder, and ~/.claude/kb-trust on every machine"
        )
    if not known:
        (_root() / SIGNER).write_text(line, encoding="ascii")
    return line


def _keep_out_of_git(key: Path) -> None:
    """Git overlooks the key, whichever version is checked out beside it: an older .gitignore does
    not name it, and `git add -A` would put it into a public repository."""
    find = ["git", "-C", str(key.parent), "rev-parse", "--git-path", "info/exclude"]
    line = os.fsencode(f"{key.name}*")
    try:
        found = subprocess.run(find, capture_output=True, check=True, timeout=30).stdout
        exclude = key.parent / os.fsdecode(found).rstrip("\n")
        text = exclude.read_bytes() if exclude.exists() else b""
        if line not in text.splitlines():
            exclude.parent.mkdir(exist_ok=True)
            with exclude.open("ab") as file:
                file.write((b"\n" if text and not text.endswith(b"\n") else b"") + line + b"\n")
    except (OSError, subprocess.SubprocessError):
        pass  # no git, or the key lies in no repository


def _sign(text: bytes, signer_line: str) -> bytes:
    """The signature, checked the way a machine will check it."""
    key = str(_signing_key())
    signature = _ssh_keygen("-Y", "sign", "-q", "-f", key, "-n", NAMESPACE, stdin=text)
    with tempfile.TemporaryDirectory() as tmp:
        known, sig = Path(tmp) / "known", Path(tmp) / "sig"
        known.write_text(signer_line, encoding="ascii")
        sig.write_bytes(signature)
        check = ("-Y", "verify", "-f", str(known), "-I", IDENTITY, "-n", NAMESPACE, "-s", str(sig))
        _ssh_keygen(*check, stdin=text)
    return signature


def _ssh_keygen(*args: str, stdin: bytes = b"") -> bytes:
    try:
        done = subprocess.run(["ssh-keygen", *args], input=stdin, capture_output=True, timeout=30)
    except FileNotFoundError:
        raise InvalidOperation("ssh-keygen is missing (package openssh-client)") from None
    if done.returncode:
        said = done.stderr.decode(errors="replace").strip().splitlines()
        raise InvalidOperation(f"ssh-keygen failed: {said[-1] if said else done.returncode}")
    return done.stdout
