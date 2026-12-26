"""scripts/rescue.sh: the vault comes back on an empty machine from the copies of one night.

The keys are made for the test; age, zstd, tar and the opening of the copies are the real ones.
Docker, make and the questions at the end are stand-ins that write down each call, and the
repository is a small copy, so nothing here can reach a service of this computer.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_install_guide import BLOCKS, CHAPTER, GUIDE
from tests.test_offsite_proof import FILES, NIGHT, Drive, _new_key, _tar, needs_age
from tests.trial_rig import COUNTS, DUMP, REPO

pytestmark = needs_age
SCRIPT = REPO / "scripts" / "rescue.sh"

# Like a real database it holds what was committed: the load must end with a COMMIT.
_DOCKER = r"""#!/usr/bin/env bash
sql=(exec kb-db psql -U kb -d kb -v ON_ERROR_STOP=1 -At -c)
printf '%s\n' "docker $*" >> "$STUB_DIR/calls"
cd "$STUB_DIR"
case "$*" in
  "compose -f docker-compose.yml version") ;;
  "container inspect kb-db") [ -f container ] ;;
  "volume ls -q") [ -z "${STUB_DOCKER_DOWN-}" ] && cat volumes ;;
  "compose -f docker-compose.yml up -d --wait db")
    [ -f first.env ] || cp -p "$OLDPWD/.env" first.env
    env | sort > shell
    touch container; echo data-server_kbdata > volumes ;;
  "exec -i -e PGOPTIONS="*" kb-db psql -U kb -d kb -q -v ON_ERROR_STOP=1 -f -")
    [ -z "${STUB_HANG-}" ] || { touch hangs; sleep 60; }
    [ -z "${STUB_LOAD_ERROR-}" ] || { printf '%s\n' "$STUB_LOAD_ERROR" >&2; exit 3; }
    cat > loading.sql
    [ "$(tail -n 1 loading.sql)" != "COMMIT;" ] || mv loading.sql loaded.sql ;;
  "${sql[*]} SELECT count(*) FROM pg_tables "*) [ -f loaded.sql ] && echo 20 || echo 0 ;;
  "${sql[*]} SELECT concat_ws("*) cat counts ;;
  "${sql[*]} SELECT setval("* | "${sql[*]} ANALYZE") ;;
  *) echo "docker stub: unexpected argv: $*" >&2; exit 99 ;;
esac
"""
_MAKE = r"""#!/usr/bin/env bash
echo "make $*" >> "$STUB_DIR/calls"
[ "${STUB_MAKE_FAILS-}" != "$1" ]
"""
_ANSWERS = """
import json, os, pathlib, time
stub = pathlib.Path(os.environ["STUB_DIR"])
with (stub / "calls").open("a") as calls:
    calls.write("asked\\n")
ports = {name: value for name, value in os.environ.items() if name.startswith("KB_")}
(stub / "ports").write_text(json.dumps(ports))
print("ok|services answer||3 of 3")
print(f"first-answer|{time.time():.0f}||")
print("skipped|search by meaning||off")
"""
GO_LIVE = [
    "COMPOSE_PROFILES=ntfy,public",
    "KB_NOTIFY_URL=https://ntfy.example.com/acme",
    "KB_OFFSITE_ENABLED=true",
]
QUIET = ["COMPOSE_PROFILES=", "KB_NOTIFY_URL=", "KB_OFFSITE_ENABLED=false"]


class Machine(Drive):
    """An empty machine: the code, and the copies of one night in ~/restore."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        for name, text in (("docker", _DOCKER), ("make", _MAKE), ("uv", "#!/bin/sh\nexit 9\n")):
            self.stand_in(name, text)
        (self.stub / "volumes").write_text("acme_data\n")
        (self.stub / "counts").write_text(COUNTS)
        self.small(_ANSWERS)
        (self.home / "kb" / "repo").symlink_to(self.tree)
        self.copies = self.home / "restore"
        self.copies.mkdir()
        self.env = {name: value for name, value in self.env.items() if name[:3] != "KB_"}
        self.pack()

    def pack(
        self, *lines: str, home: str = "", without: str = "", versions: tuple[str, ...] = ()
    ) -> None:
        """The copies of a server whose settings end in ``lines`` and whose home was ``home``."""
        self.write_settings("KB_UID=4711", *GO_LIVE, *lines)
        self.push(NIGHT, without=without)
        raw = f"{home or self.home}/kb/raw/acme"
        rows = f"1\t{raw}/one.txt\ta\n2\t\\N\tb\n3\t{raw}/two.txt\tc\n"
        table = f"COPY public.sources (id, raw_path, title) FROM stdin;\n{rows}\\.\n"
        if versions:
            table += "COPY public.schema_migrations (version, applied_at) FROM stdin;\n"
            table += "".join(f"{v}\t2026-12-24\n" for v in versions) + "\\.\n"
        end = "\n--\n-- PostgreSQL database dump complete"
        self.dumped = DUMP.replace(end, table + end)
        self.seal(f"kb-{NIGHT}.sql.zst", self.write_dump(NIGHT, self.dumped).read_bytes())
        shutil.rmtree(self.backups)
        self.backups.mkdir()
        for name in FILES:
            shutil.copy(self.remote / name, self.copies / name)

    def settings_copy(self, files: dict[str, str]) -> None:
        files = {".env": (self.settings / ".env").read_text(), **files}
        self.seal(f"kb-secrets-{NIGHT}.tar", _tar(files))
        shutil.copy(self.remote / FILES[2], self.copies / FILES[2])

    def rescue(self, key: str | None = None, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.tree / "scripts" / "rescue.sh"), str(self.copies)],
            env=self.env | env,
            input=self.key + "\n" if key is None else key,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def calls(self) -> list[str]:
        """What was done to the machine, one word each: the questions before it are left out."""
        path = self.stub / "calls"
        words = {
            "compose -f docker-compose.yml up": "database", "PGOPTIONS": "load",
            "concat_ws": "count", "setval": "ids",
            "ANALYZE": "analyze", "make ": "make", "asked": "ask",
        }  # fmt: skip
        out = []
        for line in path.read_text().splitlines() if path.exists() else []:
            for mark, word in words.items():
                if mark in line:
                    out.append(line if word == "make" else word)
        return out

    def everything(self) -> dict[str, tuple]:
        """Each file of the machine, apart from what the stand-ins write down."""
        found = {}
        for path in sorted(self.root.rglob("*")):
            if not path.is_relative_to(self.stub):
                about = path.lstat()
                found[str(path)] = (about.st_mode, about.st_size, about.st_mtime_ns)
        return found


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


ALL = [
    "database", "load", "count", "ids", "make migrate", "analyze", "make up", "ask",
]  # fmt: skip


def test_an_empty_machine_gets_its_vault_back(machine):
    machine.pack("KB_DB_URL='postgresql://kb@127.0.0.1:5433/kb?connect_timeout=5'")
    done = machine.rescue(KB_DB_URL="postgresql://kb@db.example.com/kb", COMPOSE_PROFILES="public")
    assert done.returncode == 0, done.stdout + done.stderr
    assert machine.calls() == ALL
    assert re.search(r"the vault answers, \d+\.\d minutes after the start", done.stdout)
    assert re.search(r"^  services answer +3 of 3 +ok$", done.stdout, re.M)
    assert "2 of 2 originals are in their place" in done.stdout

    # The dump as a whole, or nothing of it.
    sent = (machine.stub / "loaded.sql").read_text()
    assert sent == f"BEGIN;\n{machine.dumped}COMMIT;\n"
    assert "max_parallel_maintenance_workers=0" in (machine.stub / "calls").read_text()

    # Quiet from the first moment on, and what was there before waits beside it.
    env = (machine.tree / ".env").read_text().splitlines()
    assert (machine.stub / "first.env").read_text().splitlines() == env
    ids = [f"KB_UID={os.getuid()}", f"KB_GID={os.getgid()}"]
    assert env[-5:] == [*ids, *QUIET] and "KB_UID=4711" not in env
    old = (machine.settings / ".env").read_text().splitlines()
    assert [line for line in old if line not in (*GO_LIVE, "KB_UID=4711")] == env[:-5]
    live = machine.tree / "go-live.env"
    assert live.read_text().splitlines()[-3:] == GO_LIVE
    assert {oct(path.stat().st_mode)[-3:] for path in (live, machine.tree / ".env")} == {"600"}
    shell = (machine.stub / "shell").read_text().splitlines()
    assert "COMPOSE_PROFILES=" in shell and not [line for line in shell if line.startswith("KB_")]
    ports = {"KB_PORT": "8321", "KB_REST_PORT": "8322", "KB_WEB_PORT": "8323"}
    assert json.loads((machine.stub / "ports").read_text()) == ports

    # The other files of the settings lie where they came from, the stores of the containers not.
    assert (machine.tree / "hook-release.key").read_text() == "0" * 32
    assert not (machine.tree / "user.db").exists() and not (machine.tree / "fastmcp").exists()
    assert (machine.copies / "rescue" / "open" / "settings" / "user.db").exists()
    assert (machine.home / "kb" / "raw" / "acme" / "one.txt").read_text() == "acme/one.txt"
    assert (machine.home / "kb" / "webconf").is_dir()

    said = done.stdout + done.stderr
    assert machine.key not in said and machine.files_with(machine.key) == []
    assert not [line for line in old if "=" in line and line.split("=", 1)[1] in said.split()]
    again = machine.rescue()
    assert again.returncode == 2 and "is finished" in again.stderr and machine.calls() == ALL


@pytest.mark.parametrize("sign", ["container", "volume", ".env", "original"])
def test_a_machine_that_has_a_vault_is_left_alone(machine, sign):
    if sign == "container":
        (machine.stub / "container").touch()
    elif sign == "volume":
        (machine.stub / "volumes").write_text("acme_data\ndata-server_kbdata\n")
    elif sign == ".env":
        (machine.tree / ".env").write_text("KB_TOKEN=" + "0" * 32)
    else:
        path = machine.home / "kb" / "raw" / "acme" / "one.txt"
        path.parent.mkdir(parents=True)
        path.write_text("not from the backup")
    before = machine.everything()
    for key in (machine.key, ""):
        done = machine.rescue(key)
        assert done.returncode == 2 and "this machine has a vault already" in done.stderr
    assert machine.everything() == before and machine.calls() == []
    # Not even for a rescue that began on another machine, of which the folder was copied here.
    (machine.copies / "rescue").mkdir()
    steps = f"{NIGHT} on machine 0123\nopened\nlooked\nsettings\n"
    (machine.copies / "rescue" / "steps").write_text(steps)
    assert machine.rescue().returncode == 2 and machine.calls() == []


def test_a_vault_that_came_after_a_refused_rescue_is_left_alone(machine):
    """The rescue knows this machine, but it did not make what is here now."""
    machine.stand_in("df", "#!/bin/sh\necho Avail; echo 1000\n")
    assert machine.rescue().returncode == 2
    (machine.bin / "df").unlink()
    env = machine.tree / ".env"
    env.write_text("KB_TOKEN=" + "0" * 32)
    done = machine.rescue()
    assert done.returncode == 2 and "this machine has a vault already" in done.stderr
    assert env.read_text() == "KB_TOKEN=" + "0" * 32 and machine.calls() == []


def test_a_rescue_that_is_cut_off_while_the_settings_come_back_begins_again(machine):
    machine.stand_in("mv", "#!/bin/sh\nexit 1\n")
    assert machine.rescue().returncode == 1
    assert not (machine.tree / ".env").exists() and machine.calls() == []
    (machine.bin / "mv").unlink()
    done = machine.rescue("")
    assert done.returncode == 0 and "NOTE" not in done.stdout, done.stderr
    assert machine.calls() == ALL


def test_what_else_it_refuses(machine, tmp_path):
    before = machine.everything()

    def refused(said: str, code: int = 2, **env: str) -> None:
        done = machine.rescue(**env)
        assert done.returncode == code and said in done.stderr, done.stderr
        assert machine.calls() == [] and not (machine.tree / ".env").exists()

    refused("docker does not answer", STUB_DOCKER_DOWN="1")
    link = machine.home / "kb" / "repo"
    link.rename(tmp_path / "link")
    refused("kb/repo does not lead to")
    (tmp_path / "link").rename(link)
    for name in FILES:
        (machine.copies / name).rename(tmp_path / name)
        refused("there is no dump" if name == FILES[0] else f"{name}")
        (tmp_path / name).rename(machine.copies / name)
    assert machine.everything().keys() == before.keys(), "until now nothing was written"
    machine.stand_in("df", "#!/bin/sh\necho Avail; echo 1000\n")
    refused("has no room for the opened copies")
    (machine.bin / "df").unlink()
    machine.pack(home="/home/somebody")
    refused(f"lay below /home/somebody, not below {machine.home}.")
    machine.pack("KB_DB_URL=postgresql://kb:secret@db.example.com:5433/kb")
    shutil.rmtree(machine.copies / "rescue")
    refused("settings/.env names another database than the one that comes back here")
    machine.pack(without=".env")
    shutil.rmtree(machine.copies / "rescue")
    refused("the settings copy holds no .env")


def test_another_key_opens_nothing_and_the_right_one_goes_on(machine):
    done = machine.rescue(_new_key()[0])
    assert done.returncode == 3 and "NOT THE KEY" in done.stderr and machine.calls() == []
    assert "To go on: make rescue" in done.stderr
    assert machine.rescue().returncode == 0


def test_a_dump_that_is_cut_is_noticed_before_anything_is_put_back(machine):
    cut = machine.dumped[: machine.dumped.index("COPY public.relations")]
    path = machine.write_dump(NIGHT, cut)
    machine.seal(f"kb-{NIGHT}.sql.zst", path.read_bytes())
    path.unlink()
    shutil.copy(machine.remote / FILES[0], machine.copies / FILES[0])
    done = machine.rescue()
    assert done.returncode == 1 and "the dump is not whole" in done.stderr
    assert machine.calls() == [] and not (machine.tree / ".env").exists()


def test_a_newer_dump_needs_its_program_before_anything_is_put_back(machine):
    machine.pack(versions=("001_init", "028_project_guide", "029_said_passages", "999_acme"))
    machine.settings_copy({"master.bundle": "the program"})
    migrations = machine.tree / "migrations"
    migrations.mkdir()
    (migrations / "001_init.sql").touch()
    done = machine.rescue()
    assert done.returncode == 2 and "999_acme" in done.stderr and "newer" in done.stderr
    bundle = machine.copies / "rescue/open/settings/master.bundle"
    assert f"git fetch {bundle} master" in done.stderr
    assert "git merge --ff-only FETCH_HEAD" in done.stderr
    assert machine.calls() == [] and not (machine.tree / ".env").exists()
    (migrations / "999_acme.sql").touch()
    assert machine.rescue("", STUB_MAKE_FAILS="migrate").returncode == 1
    assert bundle.is_file() and not (machine.tree / bundle.name).exists()
    (migrations / "001_init.sql").unlink()
    again = machine.rescue("")
    assert again.returncode == 2 and "001_init" in again.stderr and machine.calls() == ALL[:5]


def test_other_numbers_than_in_the_dump_stop_it_before_the_services(machine):
    (machine.stub / "counts").write_text(COUNTS.replace("items=3", "items=2"))
    done = machine.rescue()
    assert done.returncode == 1 and "does not hold what the dump" in done.stderr
    assert "items=3\titems=2" in done.stderr
    assert machine.calls() == ALL[:3]
    # The database is not empty any more, so nothing is loaded into it a second time.
    assert machine.rescue().returncode == 1
    assert machine.calls() == [*ALL[:3], "database", "count"]


def test_an_error_in_the_dump_leaves_the_database_empty(machine):
    text = 'psql:<stdin>:7: ERROR:  extra data\nCONTEXT:  COPY items, line 1: "a private title"'
    done = machine.rescue(STUB_LOAD_ERROR=text)
    assert done.returncode == 1 and "extra data" in done.stderr
    assert "a private title" not in done.stderr + done.stdout
    # Nor is anything kept when the file breaks off on the way in.
    dump = machine.copies / "rescue" / "open" / f"kb-{NIGHT}.sql.zst"
    whole = dump.read_bytes()
    dump.write_bytes(whole[:-20])
    assert machine.rescue().returncode == 1 and not (machine.stub / "loaded.sql").exists()
    dump.write_bytes(whole)
    assert machine.rescue().returncode == 0
    assert machine.calls() == ["database", "load"] * 2 + ALL


@pytest.mark.parametrize("name", ["SIGKILL", "SIGTERM"])
def test_a_rescue_that_is_cut_off_in_the_load_goes_on(machine, name):
    """The command is the same, and the key is not needed again."""
    proc = subprocess.Popen(
        ["bash", str(machine.tree / "scripts" / "rescue.sh"), str(machine.copies)],
        env=machine.env | {"STUB_HANG": "1"},
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    proc.stdin.write(machine.key.encode())
    proc.stdin.close()
    for _ in range(600):
        if (machine.stub / "hangs").exists():
            break
        time.sleep(0.1)
    refused = machine.rescue("")
    assert refused.returncode == 2 and "another rescue" in refused.stderr
    os.killpg(proc.pid, getattr(signal, name))
    proc.wait(timeout=60)
    done = machine.rescue("")
    assert done.returncode == 0 and "going on where it stopped" in done.stdout, done.stderr
    assert machine.calls() == ["database", "load", *ALL]


@pytest.mark.parametrize(
    "target, first, then",
    [
        ("migrate", ALL[:5], ["database", *ALL[3:]]),
        ("up", ALL[:7], ["database", *ALL[6:]]),
    ],
)
def test_each_step_is_done_once(machine, target, first, then):
    done = machine.rescue(STUB_MAKE_FAILS=target)
    assert done.returncode == 1 and "To go on: make rescue DIR=" in done.stderr
    assert machine.calls() == first
    assert machine.rescue("").returncode == 0
    assert machine.calls() == [*first, *then]


def test_two_nights_never_meet_in_one_vault(machine):
    """Newer copies that come into the folder half way are not taken for the first ones."""
    assert machine.rescue(STUB_MAKE_FAILS="migrate").returncode == 1
    newer = [machine.copies / name.replace(NIGHT, "2026-12-25") for name in FILES]
    for name, path in zip(FILES, newer, strict=True):
        shutil.copy(machine.copies / name, path)
    done = machine.rescue()
    assert done.returncode == 2 and "this machine has a vault already" in done.stderr
    assert machine.calls() == ALL[:5]
    for path in newer:
        path.unlink()
    assert machine.rescue("").returncode == 0


def test_a_vault_that_does_not_answer_is_said(machine):
    (machine.tree / "scripts" / "trial_checks.py").write_text(
        'print("failed|services answer||2 of 3")\nraise SystemExit(1)\n'
    )
    done = machine.rescue()
    assert done.returncode == 1 and "the vault does not answer as it should" in done.stderr
    assert re.search(r"^  services answer +2 of 3 +failed$", done.stdout, re.M)


def test_originals_of_another_night_are_noticed(machine):
    folder = machine.root / f"raw-{NIGHT}" / "acme"
    for name in ("one.txt", "two.txt"):
        (folder / name).rename(folder / f"other-{name}")
    path = machine.backups / f"kb-raw-{NIGHT}.tar.zst"
    tar = ["tar", "-C", str(folder.parent), "-cf", "-", "."]
    machine._compress(subprocess.run(tar, capture_output=True, check=True).stdout, path)
    machine.seal(f"kb-raw-{NIGHT}.tar.zst", path.read_bytes())
    shutil.copy(machine.remote / FILES[1], machine.copies / FILES[1])
    done = machine.rescue()
    assert done.returncode == 1 and "0 of 2 originals are in their place" in done.stdout
    assert "make up" not in machine.calls()


def test_the_open_copies_of_the_backup_disk_will_do(machine):
    """There only the settings are encrypted. And they need not be copied: links to them do."""
    disk = machine.root / "disk"
    disk.mkdir()
    for name in FILES:
        sealed = machine.copies / name
        there = disk / name
        sealed.rename(there)
        if name in FILES[:2]:
            opened = subprocess.run(
                [shutil.which("age"), "-d", "-i", "-", str(there)], input=machine.key.encode(),
                capture_output=True, check=True,
            )  # fmt: skip
            there = there.with_suffix("")
            there.write_bytes(opened.stdout)
        (machine.copies / there.name).symlink_to(there)
    done = machine.rescue()
    assert done.returncode == 0, done.stdout + done.stderr
    assert (machine.copies / f"kb-{NIGHT}.sql.zst").exists()
    assert not (machine.copies / "rescue" / "open" / f"kb-{NIGHT}.sql.zst").exists()


def test_a_file_that_is_there_already_is_kept(machine):
    (machine.tree / "hook-release.key").write_text("another one")
    done = machine.rescue()
    assert done.returncode == 0 and "NOTE: hook-release.key was here before" in done.stdout
    assert (machine.tree / "hook-release.key").read_text() == "another one"


@pytest.mark.parametrize("signer", [True, False])
def test_the_public_line_comes_back_and_a_missing_signing_key_is_said(machine, signer):
    machine.write_settings("KB_HOOK_RELEASES=~/kb/releases")
    machine.settings_copy({"signer": "public line"} if signer else {})
    done = machine.rescue()
    assert done.returncode == 0, done.stderr
    assert "no signing key" in done.stderr and "no computer" in done.stderr
    assert "docs/INSTALL.md" in done.stderr
    if signer:
        assert (machine.home / "kb/releases/signer").read_text() == "public line"
    assert not (machine.tree / "signer").exists()


def test_only_named_settings_and_no_program_files_come_back(machine):
    programs = [
        "docker-compose.override.yml",
        "Makefile",
        "run.sh",
        "run.py",
        "config.toml",
        "scripts/tool",
        "src/sitecustomize.py",
        ".git/config",
        "systemd/kb.service",
    ]
    (machine.tree / "link").symlink_to(machine.home)
    machine.write_settings(
        f'KB_SETTINGS_BACKUP_PATHS="custom/value.txt link/out.txt {" ".join(programs)}"',
        "KB_HOOK_SIGNING_KEY=keys/agent.key",
    )
    good = ["oauth.env", "eval/golden.yaml", "custom/value.txt", "keys/agent.key"]
    bad = ["extra.txt", "link/out.txt", *programs]
    machine.settings_copy(dict.fromkeys([*good, *bad], "invented"))
    done = machine.rescue()
    assert done.returncode == 0 and "no signing key" not in done.stderr, done.stderr
    assert "compose -f docker-compose.yml up" in (machine.stub / "calls").read_text()
    for name in good:
        assert (machine.tree / name).read_text() == "invented"
    for name in bad:
        assert name in done.stdout and (machine.copies / "rescue/open/settings" / name).is_file()
        assert not (machine.tree / name).exists() or (machine.tree / name).read_text() != "invented"


# --- what stands in the script and in the guide ---------------------------------------------------
def test_the_guide_brings_the_real_lines_back(machine):
    assert machine.rescue().returncode == 0
    machine.stand_in("systemctl", '#!/bin/sh\necho "systemctl $*" >> "$STUB_DIR/calls"\n')
    (block,) = [block for block in BLOCKS if "go-live.env" in block]
    command = ["bash", "-euo", "pipefail", "-c", block]
    subprocess.run(command, cwd=machine.tree, env=machine.env, check=True)
    lines = (machine.tree / ".env").read_text().splitlines()
    assert lines[-3:] == GO_LIVE and not set(QUIET) & set(lines)
    assert not (machine.tree / "go-live.env").exists()
    assert machine.calls() == [*ALL, "make up"]
    assert (machine.stub / "calls").read_text().splitlines()[-2:] == [
        "make up",
        "systemctl --user restart kb-worker.service",
    ]


def test_the_script_and_the_guide_raise_the_ids_in_the_same_way():
    (by_hand,) = re.findall(r'-c "(SELECT setval.*?)"', GUIDE, re.S)
    (here,) = re.findall(r'sql "(SELECT setval.*?)"', SCRIPT.read_text(), re.S)
    assert " ".join(here.split()) == " ".join(by_hand.split())


def test_nothing_in_the_script_takes_anything_away():
    text = SCRIPT.read_text()
    assert not re.search(r"\bdocker (compose )?(rm|stop|kill|down|volume (rm|prune))\b", text)
    assert not re.search(r"\b(DROP|TRUNCATE|DELETE)\b", text)
    assert re.findall(r"^\s*rm .*", text, re.M) == ['  rm -rf -- "${OPEN}"']
    assert "make rescue DIR=" in CHAPTER


def test_the_paths_of_the_originals_are_read_from_the_dump(tmp_path):
    counts, paths = (REPO / "scripts" / name for name in ("dump_counts.awk", "dump_paths.awk"))
    rows = "1\t/a b/kb/raw/x\n2\t\\N\n3\t/a b/kb/raw/y\n"
    sources = f"COPY public.sources (id, raw_path) FROM stdin;\n{rows}\\.\n"
    text = DUMP.replace("COPY public.items", sources + "COPY public.items")

    def look(dump: str) -> tuple[int, str, str]:
        out = tmp_path / "paths"
        out.write_text("")
        done = subprocess.run(
            ["awk", "-v", f"paths={out}", "-f", str(counts), "-f", str(paths)], input=dump,
            capture_output=True, text=True,
        )  # fmt: skip
        return done.returncode, done.stdout, out.read_text()

    assert look(text) == (0, COUNTS + "items_max=3\n", "/a b/kb/raw/x\n/a b/kb/raw/y\n")
    assert look(DUMP) == (0, COUNTS + "items_max=3\n", "")
    last = "-- PostgreSQL database dump complete\n"
    assert look(text[: text.index(last)])[0] == 3
    # A note that quotes the last line of a dump does not count for it.
    assert look(text[: text.index("COPY public.relations")] + last + "x\n" * 9)[0] == 3
