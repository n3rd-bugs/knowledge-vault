"""docs/INSTALL.md names only commands that exist.

Its restore chapter is read once, on the worst day, and nobody can rehearse it often. So each
command, service, container, unit and path in it is checked against the code it belongs to.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import typer
import yaml

from kbcli.main import app
from kbcore import supersede
from kbcore.config import Settings
from kbcore.db import transaction
from kbcore.errors import NotFound
from kbcore.ingest import ingest
from kbworker import answers
from kbworker.contradiction_blanks import BLANKS_FILE
from kbworker.powerguard import BATTERY_PAUSE_MARKER
from kbworker.summary_stamps import SUMMARY_STAMPS_FILE

ROOT = Path(__file__).resolve().parents[1]
GUIDE = (ROOT / "docs/INSTALL.md").read_text(encoding="utf-8")
BLOCKS = re.findall(r"```bash\n(.*?)```", GUIDE, re.S)
# One command per line: continuations joined, comments gone, and the code inside the text too.
LINES = [
    re.sub(r"\s+#\s.*", "", line).strip()
    for block in BLOCKS
    for line in re.sub(r"\\\n\s*", " ", block).splitlines()
] + re.findall(r"`([^`\n]+)`", re.sub(r"```.*?```", "", GUIDE, flags=re.S))
CHAPTER = GUIDE[GUIDE.index("## 9. Restore a backup") :]
COMPOSE_FILE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
COMPOSE = COMPOSE_FILE["services"]


def _found(pattern: str) -> set[str]:
    return {m for line in LINES for m in re.findall(pattern, line)}


def test_every_kb_command_and_option_exists():
    calls = _found(r"uv run kb ([^|;<>)]+)")
    assert len(calls) > 8
    for call in calls:
        node = typer.main.get_command(app)
        words = shlex.split(call)
        while hasattr(node, "commands"):  # not isinstance: typer brings its own copy of click
            word = words.pop(0)
            assert word in node.commands, f"kb {call}"
            node = node.commands[word]
        known = {opt for param in node.params for opt in param.opts}
        assert {w for w in words if w.startswith("--")} <= known, f"kb {call}"


def test_every_script_flag_and_make_target_exists():
    scripts = _found(r"((?:scripts|contrib)/[\w./-]+\.sh(?: --[\w-]+)*)")
    assert {"scripts/backup.sh --accept-fewer", "scripts/install_systemd.sh"} <= scripts
    hook = "contrib/claude/kb-session-flush/kb-flush-backfill.sh"
    for call in scripts | {f"{hook} {flag}" for flag in _found(r"kb-flush-backfill\.sh (--\w+)")}:
        path, *flags = call.split()
        text = (ROOT / path).read_text(encoding="utf-8")
        assert all(re.search(rf"^\s*{flag}\)", text, re.M) for flag in flags), call
    targets = set(re.findall(r"^([\w-]+):", (ROOT / "Makefile").read_text(), re.M))
    assert _found(r"^make ([\w-]+)") <= targets


def test_every_service_container_unit_and_profile_exists():
    containers = {svc["container_name"] for svc in COMPOSE.values()}
    named = " ".join(
        line for line in LINES if re.match(r"docker (stop|exec|cp)|for t in|echo", line)
    )
    assert set(re.findall(r"\bkb-(?:db|ntfy|cloudflared|mcp-public|mcp|rest|web)\b", named)) <= (
        containers
    )
    assert _found(r"docker stop ((?:kb-[\w-]+ ?)+)") == {
        # everything that writes to the database, the tunnel first; ntfy goes on paging
        "kb-cloudflared kb-mcp-public kb-mcp kb-rest kb-web"
    }
    profiles = {p for svc in COMPOSE.values() for p in svc.get("profiles", [])}
    assert _found(r"--profile (\w+)") <= profiles
    run = _found(r"docker compose run .*--entrypoint chown (\S+)")
    assert run | _found(r"docker compose (?:build|up -d --wait|stop) (\S+)") <= set(COMPOSE)
    for unit in _found(r"\bkb-[\w@-]+\.(?:service|timer)\b"):
        assert (ROOT / "systemd" / re.sub(r"@\w+", "@", unit)).exists(), unit


@pytest.mark.parametrize("store", ["/home/app/.local/share/fastmcp", "/var/lib/ntfy/user.db"])
def test_the_container_stores_go_back_to_where_the_backup_found_them(store):
    bundle = (ROOT / "scripts/settings_bundle.py").read_text(encoding="utf-8")
    (container,) = set(re.findall(rf'\("([\w-]+)", "{re.escape(store)}"', bundle))
    assert any(f"{container}:{store}" in line for line in LINES if line.startswith("docker cp"))


@pytest.mark.parametrize("part", ["## 6. A public address", "## 9. Restore a backup"])
def test_every_volume_that_docker_makes_for_root_is_handed_over(part):
    """A service that runs as a user cannot write to a new volume: it restarts without end."""
    text = GUIDE[GUIDE.index(part) :].split("\n## ")[0]
    handed = re.findall(r"--user 0 --entrypoint chown (\S+) (?:\\\n\s*)?-R .*? (/\S+)", text)
    needed = {
        (name, mount.split(":")[1])
        for name, service in COMPOSE.items()
        for mount in service.get("volumes", [])
        if "user" in service and mount.split(":")[0] in COMPOSE_FILE["volumes"]
    }
    assert len(needed) == 2 and set(handed) == needed


def test_the_restore_keeps_the_order_that_works():
    """Each of these done one step too early loses something, and says nothing."""
    steps = [
        "COMPOSE_PROFILES=/' .env",  # no tunnel to a half-loaded database
        "docker compose up -d --wait db",
        "&& echo 'COMMIT;'",  # only behind a whole dump: psql takes a cut one for its end
        "SELECT count(*)",
        "setval(",  # before the first new row
        "make migrate\n",
        "kb principal revoke",  # before the tunnel
        "kb queue coverage",  # before the first new piece of a session
        "docker compose --profile public --profile ntfy create",
        "make up\n",
        "bash scripts/install_systemd.sh",  # before the page is looked at
        "systemctl --user stop 'kb-*.timer'",  # the installer starts them
        "Look at the page",
        "the old value of `COMPOSE_PROFILES`",
        "kb-flush-backfill.sh --seed",
        "Connect it again",
        "scripts/backup.sh --accept-fewer",  # or the first nightly backup calls it a loss
        "Start the timers",
    ]
    places = [CHAPTER.index(step) for step in steps]
    assert places == sorted(places)


def test_the_state_folder_keeps_no_number_of_the_old_rows():
    """The counters begin a million higher (9.5) and the machines send first (9.10), so the reader
    of the answers went on behind all that was restored: those without a note never got one."""
    (names,) = _found(r"^rm -f ~/kb/state/\{([\w,-]+)\}\.json")
    markers = {answers.MARKER, BLANKS_FILE, BATTERY_PAUSE_MARKER, SUMMARY_STAMPS_FILE}
    assert {f"{name}.json" for name in names.split(",")} == markers


def test_a_new_machine_goes_public_last():
    """Whoever comes in earlier finds a token that was revoked, or hides what is missing of a
    session. And while the old server can start too, both answer."""
    steps = [
        "The home folder must",  # or no original is found
        "make rescue DIR=",
        "ollama list",  # nothing can be saved without the model
        "kb principal revoke",
        "kb queue coverage",
        "docker compose --profile public --profile ntfy create",
        "bash scripts/install_systemd.sh",
        "cat go-live.env >> .env",
        "The old server must never start",
        "kb-flush-backfill.sh --push",
        "Connect it again",
    ]
    places = [CHAPTER.index(step) for step in steps]
    assert places == sorted(places)


def test_the_guide_says_what_comes_back_with_the_settings_copy():
    bundle = (ROOT / "scripts/settings_bundle.py").read_text(encoding="utf-8")
    (default,) = re.findall(r"^DEFAULT = \((.*?)\)", bundle, re.M | re.S)
    (listed,) = re.findall(r"^- \*\*In the settings copy:\*\*(.*?)^- ", CHAPTER, re.M | re.S)
    names = re.findall(r"[\w.]*\.env|eval/", default)
    assert len(set(names)) == 5 and [name for name in names if f"`{name}`" not in listed] == []


def test_a_new_machine_has_the_units_before_it_needs_one():
    """Nothing else installs them: neither the bridge through which the containers reach Ollama,
    nor the notice of a failed unit. And the timers that the installer starts come last."""
    installed = CHAPTER.index("bash scripts/install_systemd.sh")
    first_use = re.search(r"systemctl --user (?:enable|start|restart)\b", CHAPTER)
    assert first_use and installed < first_use.start()
    installer = (ROOT / "scripts/install_systemd.sh").read_text(encoding="utf-8")
    started = re.findall(r"^systemctl --user enable --now (\S+\.timer)$", installer, re.M)
    (line,) = re.findall(r"New machine: `systemctl --user start ([^`]+)`", CHAPTER)
    assert sorted(line.split()) == sorted(started)


def test_a_new_machine_gets_every_model_that_the_old_settings_name():
    """Step 3 loads the two default models. The first nightly pass of a server that used others
    would read nothing."""
    (pattern,) = re.findall(r"grep -E '(\S+)' \.env", CHAPTER)
    named = {
        name.upper()
        for name, field in Settings.model_fields.items()
        if field.annotation is str and re.search("model|ensemble|judge", name)
    }
    assert {"KB_EMBED_MODEL", "KB_EXTRACT_ENSEMBLE", "KB_ENSEMBLE_SECONDARY_JUDGE"} < named
    assert [name for name in named if not re.search(pattern, f"{name}=x")] == []


# --- the lines that do more than call a program ---------------------------------------


def _bash(tmp_path: Path, script: str) -> str:
    """Run a piece of the guide in bash, with an invented home and the stubs in its bin/."""
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    command = ["bash", "-euo", "pipefail", "-c", script.replace("DATE", "2026-12-22")]
    return subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout


def _run_block(tmp_path: Path, part: str, until: str = "") -> str:
    """Run the guide's own block that holds ``part``."""
    (block,) = [b for b in BLOCKS if part in b]
    return _bash(tmp_path, block.split(until)[0] if until else block)


def _stub(tmp_path: Path, name: str, body: str) -> None:
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / name).write_text(f"#!/bin/bash\n{body}\n")
    (tmp_path / "bin" / name).chmod(0o755)


def test_the_row_count_of_a_dump(tmp_path):
    dump = (
        "COPY public.access_log (id) FROM stdin;\n1\n\\.\n"
        "COPY public.chunks (id, text) FROM stdin;\n1\tCOPY public.items (x\n2\t\\\\.\n\\.\n"
        "COPY public.items (id, title) FROM stdin;\n1\ta\n2\tb\n3\tc\n\\.\n"
        "COPY public.relations (src, dst) FROM stdin;\n\\.\n"
    )
    (tmp_path / "restore").mkdir()
    out = tmp_path / "restore/kb-2026-12-22.sql.zst"
    subprocess.run(["zstd", "-q", "-o", str(out)], input=dump.encode(), check=True)
    counted = _run_block(tmp_path, "COPY public", until="for t in")
    assert counted.split("\n") == ["public.chunks 2", "public.items 3", "public.relations 0", ""]


def test_a_dump_that_breaks_off_is_never_committed(tmp_path):
    """psql takes the end of a cut stream for the end of the dump, and would keep the half."""
    dump = "".join(f"SELECT {n};\n" for n in range(50000)).encode()
    packed = subprocess.run(["zstd", "-q"], input=dump, capture_output=True, check=True).stdout
    (tmp_path / "restore").mkdir()
    _stub(tmp_path, "docker", '[ "$1" != exec ] || cat > "$HOME/sent"')
    path = tmp_path / "restore/kb-2026-12-22.sql.zst"
    path.write_bytes(packed)
    _run_block(tmp_path, "COMMIT;")
    assert (tmp_path / "sent").read_bytes() == b"BEGIN;\n" + dump + b"COMMIT;\n"
    path.write_bytes(packed[: len(packed) // 2])
    with pytest.raises(subprocess.CalledProcessError):
        _run_block(tmp_path, "COMMIT;")
    assert b"COMMIT" not in (tmp_path / "sent").read_bytes()


def test_the_seeds_are_asked_for_every_machine_that_may_still_send(tmp_path):
    (tmp_path / "restore").mkdir()
    _stub(tmp_path, "uv", '[ "$*" != "run kb principal list" ] || exec cat "$HOME/list"\necho "$*"')
    (tmp_path / "list").write_text(
        "acme-api@laptop  [token:token]  role=contributor  active\n    grants: acme-api(rw)\n"
        "alice  [google:alice@example.com]  role=reader  active\n    grants: acme-api\n"
        "acme-api@old  [token:token]  role=contributor  REVOKED\n    grants: acme-api(rw)\n"
    )
    _run_block(tmp_path, "seeds.txt")
    assert (tmp_path / "restore/seeds.txt").read_text().splitlines() == [
        "run kb queue coverage --box owner",
        "run kb queue coverage --box acme-api@laptop",
    ]


def test_the_timers_that_come_back_do_not_begin_a_pass_at_once(tmp_path):
    """A timer that counts from the start of the machine fires as soon as it is started later.
    The one for the pass after a start would read for hours in the middle of the day."""
    timers = {p.name: p.read_text() for p in (ROOT / "systemd").glob("*.timer")}
    at_boot = {
        name for name, text in timers.items() if re.search(r"^On(Boot|Startup)Sec=", text, re.M)
    }
    assert at_boot == {"kb-consolidate-boot.timer"}
    (tmp_path / "restore").mkdir()
    (tmp_path / "restore/timers.txt").write_text("\n".join(timers) + "\n")
    _stub(tmp_path, "systemctl", 'echo "$*"')
    (command,) = [c for c in LINES if "timers.txt" in c and "systemctl --user start" in c]
    started = _bash(tmp_path, command).split()
    assert started[:2] == ["--user", "start"] and set(started[2:]) == timers.keys() - at_boot


def test_a_lost_id_is_never_given_out_again(kb):
    """Sessions and notes still name the ids of the lost hours. A new row with such an id would
    be superseded or linked in place of the one that was meant."""
    (sql,) = re.findall(r'-c "(SELECT setval.*?)"', GUIDE, re.S)
    last = ingest("acme", "note", "the last item in the dump", "one")
    with transaction() as conn:
        conn.execute(sql.replace("'public'", "'kb_test'"))
    assert ingest("acme", "note", "the first item after the restore", "two") > last + 1_000_000
    with pytest.raises(NotFound):
        supersede.supersede(last + 1, new_body="three", reason="a correction")
