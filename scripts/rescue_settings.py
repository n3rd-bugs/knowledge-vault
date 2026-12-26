"""Put back only the settings this checkout knows. Treat the opened .env as data."""

import filecmp
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values
from settings_bundle import ALWAYS, DEFAULT, PROGRAM, SIGNER


def program(path: Path) -> bool:
    return (
        path.parts[0] in {"scripts", "src", ".git", "systemd", ".venv"}
        or path.name.lower() in {"makefile", "gnumakefile", "dockerfile"}
        or path.match("docker-compose*.yml")
        or path.match("docker-compose*.yaml")
        or path.name.endswith((".sh", ".py", ".toml", ".sql", ".awk"))
    )


def restore(folder: Path) -> None:
    root = Path.cwd()
    env = dotenv_values(folder / ".env", interpolate=False)
    extra = (env.get("KB_SETTINGS_BACKUP_PATHS") or "").split()
    key = Path(env.get("KB_HOOK_SIGNING_KEY") or ALWAYS)
    allowed = {
        Path(name) for name in [*DEFAULT.split(), ALWAYS, *extra] if not name.startswith("-")
    }
    allowed.add(key)
    releases = Path(env.get("KB_HOOK_RELEASES") or "~/kb/hook-releases").expanduser()
    separate = {".env", "user.db", "user.db-wal", PROGRAM}
    have_key = False
    for source in folder.rglob("*"):
        name = source.relative_to(folder)
        if name.as_posix() in separate or name.parts[0] == "fastmcp":
            continue
        if not source.is_symlink() and source.is_dir():
            continue
        # Only the public line belongs outside the checkout.
        signer = name == Path(SIGNER)
        target = releases / SIGNER if signer else name
        dest = target.resolve()
        if (
            source.is_symlink()
            or not source.is_file()
            or (not signer and (name not in allowed or dest != root / name))
            or (dest.is_relative_to(root) and program(dest.relative_to(root)))
        ):
            print(f"rescue: left {name} in {folder}")
            continue
        have_key |= name == key and not signer
        if not target.exists() and not target.is_symlink():
            subprocess.run(["install", "-D", "-m", "600", "--", source, target], check=True)
        elif not filecmp.cmp(source, target, shallow=False):
            print(f"rescue: NOTE: {target} was here before and stays as it is")
    if not have_key:
        print(
            "rescue: no signing key in the copy. Until it is back, no computer will take a hook "
            "update from this server. See docs/INSTALL.md, step 8.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    restore(Path(sys.argv[1]))
