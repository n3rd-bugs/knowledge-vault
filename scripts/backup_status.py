#!/usr/bin/env python3
"""Publish non-secret backup telemetry from backup.sh's EXIT trap."""

import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path


def read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".backup-status-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def size(name: str) -> int:
    try:
        return Path(name).stat().st_size if name else 0
    except OSError:
        return 0


def fingerprint(recipient: str) -> str:
    """What a page may show of a public key, "" for anything that is none."""
    known = re.fullmatch(r"age1[0-9a-z]{58}", recipient)
    return recipient[:10] + "..." + recipient[-6:] if known else ""


def written_at(name: str) -> str:
    """When the dump itself was finished; this helper runs after the upload, hours later."""
    return datetime.fromtimestamp(Path(name).stat().st_mtime, UTC).isoformat()


def main() -> None:
    env = os.environ
    now = datetime.now(UTC).isoformat()
    state = Path(env.get("KB_STATE_DIR") or "~/kb/state").expanduser() / "backup-last.json"
    conf = Path(env.get("KB_OFFSITE_CONF") or "~/kb/webconf/offsite.env").expanduser()
    rclone = Path(env.get("KB_RCLONE_CONF_DIR") or "~/kb/webconf/rclone").expanduser()
    try:
        account = (rclone / "drive_account").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        account = ""
    if not re.fullmatch(r"[A-Za-z0-9._+\-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", account):
        account = ""
    remote = env.get("KB_RCLONE_REMOTE", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}:[A-Za-z0-9._/-]*", remote):
        remote = ""
    if (rclone / "drive_token.json").exists() or (rclone / "rclone.conf").exists():
        remote = "gdrive:kb-backups"
    key = fingerprint(env.get("KB_AGE_RECIPIENT", ""))
    dest = {"fingerprint": key, "remote": remote, "account": account}
    previous = read(state)
    good, suspect = env["SIDECAR_OK"] == "true", env.get("SUSPECT", "")
    record = {
        "started_at": env["BACKUP_STARTED"],
        "ended_at": now,
        "mode": env["BACKUP_MODE"],
        "result": "ok" if sys.argv[1] == "0" else "failed",
        "dump_bytes": size(env["OUT"]) if good else previous.get("dump_bytes", 0),
        "raw_bytes": size(env.get("RAW_OUT", "")),
        "sidecar_ok": good,
        "offsite_enabled": env.get("KB_OFFSITE_ENABLED", "false").lower() in ("true", "1", "yes"),
        "last_dump_at": written_at(env["OUT"]) if good else previous.get("last_dump_at"),
        "last_offsite_at": now if env["OFFSITE_STATE"] == "ok" else previous.get("last_offsite_at"),
        "destination": dest,
    }
    if suspect:
        record["suspect"] = suspect
    if record["offsite_enabled"]:
        record["offsite_enabled_at"] = (
            previous.get("offsite_enabled_at") if previous.get("offsite_enabled") is True else now
        ) or now
    drill = read(state.parent / "restore-drill.json")
    record["offsite_proven_at"] = (
        drill.get("time")
        if drill.get("mode") == "offsite" and drill.get("result") == "pass"
        else previous.get("offsite_proven_at")
    )
    # A leg that a flag skipped, or that a failed run never reached, says nothing about the
    # copies that exist, so its last result stays, with its time. A result for another
    # destination does not. No flag skips the settings: there "skipped" means that their key
    # is missing, and that is news.
    died = record["result"] == "failed"
    not_asked = {
        "settings": env["SETTINGS_STATE"] == "unreached",
        "archive": (died or "no-archive" in record["mode"]) and bool(env.get("KB_ARCHIVE_DIR")),
        "offsite": (died or "local-only" in record["mode"])
        and record["offsite_enabled"]
        and previous.get("destination") == dest,
    }
    for leg in ("settings", "archive", "offsite"):
        state_word, before = env[leg.upper() + "_STATE"], previous.get(leg)
        was = before.get("state") if isinstance(before, dict) else None
        known = was in ("ok", "partial", "failed") or (was, leg) == ("skipped", "settings")
        done = state_word not in ("skipped", "unreached")
        if not done and not_asked[leg] and known:
            record[leg] = {**before, "at": before.get("at") or previous.get("ended_at")}
            continue
        record[leg] = {"state": state_word, "seconds": int(env[leg.upper() + "_SECONDS"])}
        if done:
            record[leg]["at"] = now
    if isinstance(previous.get("destination"), dict) and previous["destination"] != dest:
        record["dest_previous"] = previous["destination"]
        record["dest_changed_at"] = now
    elif previous.get("dest_changed_at") and previous.get("dest_previous"):
        record["dest_previous"] = previous["dest_previous"]
        record["dest_changed_at"] = previous["dest_changed_at"]
    write(state, record)
    web_path = conf.parent / "backup-status.json"
    old_web = read(web_path)
    backups = Path(env.get("KB_BACKUPS") or "~/kb/backups").expanduser()
    dumps = sorted(backups.glob("kb-????-??-??.sql.zst"))
    last_dump = (
        datetime.fromtimestamp(dumps[-1].stat().st_mtime, UTC).isoformat() if dumps else None
    )
    last_offsite = old_web.get("last_offsite_at")
    try:
        if not isinstance(last_offsite, str) or datetime.fromisoformat(last_offsite).tzinfo is None:
            last_offsite = None
    except ValueError:
        last_offsite = None
    web = {
        "last_dump_at": last_dump,
        "dump_count": len(dumps),
        "last_offsite_at": now if env["OFFSITE_STATE"] == "ok" else last_offsite,
        "destination": dest,
        "settings_key": fingerprint(env.get("KB_SECRETS_RECIPIENT", "")),
    }
    write(web_path, web)


if __name__ == "__main__":
    main()
