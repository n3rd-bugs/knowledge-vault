#!/usr/bin/env python3
"""Render host-owned rclone configuration from untrusted Drive token data."""

import json
import os
import re
import sys
import tempfile
from pathlib import Path


def main() -> None:
    token_path, legacy_path, oauth_path, output_dir = map(Path, sys.argv[1:])
    if token_path.exists():
        raw = token_path.read_text(encoding="utf-8")
    else:
        section = ""
        tokens = []
        for line in legacy_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
            elif section == "gdrive" and re.match(r"^token\s*=", line):
                tokens.append(line.split("=", 1)[1].strip())
        if len(tokens) != 1:
            raise ValueError("invalid legacy Drive token")
        raw = tokens[0]

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate token key")
            result[key] = value
        return result

    token = json.loads(raw, object_pairs_hook=unique)
    keys = {"access_token", "token_type", "refresh_token", "expiry"}
    if (
        not isinstance(token, dict)
        or token.keys() != keys
        or any(not isinstance(v, str) for v in token.values())
        or not token["refresh_token"].strip()
        or not token["token_type"].strip()
    ):
        raise ValueError("invalid Drive token")
    values = {}
    for line in oauth_path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"):
            if key in values or not re.fullmatch(r"[A-Za-z0-9._-]+", value):
                raise ValueError("invalid oauth.env credentials")
            values[key] = value
    if len(values) != 2:
        raise ValueError("missing oauth.env credentials")
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_dir.chmod(0o700)
    config = (
        "[gdrive]\ntype = drive\nscope = drive.file\n"
        f"client_id = {values['GOOGLE_CLIENT_ID']}\n"
        f"client_secret = {values['GOOGLE_CLIENT_SECRET']}\n"
        f"token = {json.dumps(token, ensure_ascii=True, separators=(',', ':'))}\n"
    )
    fd, name = tempfile.mkstemp(dir=output_dir, prefix=".rclone-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(config)
        os.replace(name, output_dir / "rclone.conf")
    finally:
        if os.path.exists(name):
            os.unlink(name)


if __name__ == "__main__":
    try:
        main()
    except (OSError, UnicodeError, ValueError, TypeError):
        print(
            "offsite: FAIL — invalid Drive token or missing/invalid oauth.env credentials",
            file=sys.stderr,
        )
        sys.exit(1)
