"""What the tests of scripts/trial.sh run it with: a home folder of their own, stand-ins for docker
and systemctl, and the test database behind the socket where a trial expects its container's.

Everything else is real: the sealed box, git, zstd, tar, and the services on the copy of this code.
"""

from __future__ import annotations

import contextlib
import os
import select
import socket
import struct
import subprocess
import threading
from pathlib import Path

from kbcore import db

REPO = Path(__file__).resolve().parents[1]
TRIAL = REPO / "scripts" / "trial.sh"

# Words with a tab, a line break and a backslash in them, as pg_dump writes them, a table without
# rows, and a table that is not counted.
DUMP = (
    "--\n-- PostgreSQL database dump\n--\n\n"
    "COPY public.chunks (id, item_id, embedding, text) FROM stdin;\n"
    "1\t1\t[1,2]\tone\\ttwo\\nthree\n2\t1\t\\N\t\\\\.\n\\.\n"
    "COPY public.items (id, title) FROM stdin;\n1\ta\n2\tb\\\\\n3\tc\n\\.\n"
    "COPY public.projects (name) FROM stdin;\nacme\n\\.\n"
    "COPY public.relations (src_id, dst_id) FROM stdin;\n\\.\n"
    "\n--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict abc\n\n"
)
COUNTS = "items=3\nchunks=2\nrelations=0\nchunks_null_embedding=1\n"

_DOCKER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/docker.log"
made="$STUB_DIR/container"  # holds the label while there is a container
case "$*" in
  version) exit "${STUB_DOCKER_RC-0}" ;;
  "container inspect kb-trial") [ -f "$made" ] ;;
  "container inspect -f {{index .Config.Labels \"kb.trial\"}} kb-trial") cat "$made" 2>/dev/null ;;
  "run -d --name kb-trial "*)
    [ -z "${STUB_NAME_TAKEN-}" ] || { echo /home/other/kb/trial > "$made"; exit 125; }
    for word in "$@"; do
      case "$word" in
        kb.trial=*) echo "${word#kb.trial=}" > "$made" ;;
        type=bind,source=*,target=/var/run/postgresql)
          word="${word#type=bind,source=}"
          ln "$STUB_DIR/pg.sock" "${word%,target=*}/.s.PGSQL.5432" ;;
        type=bind,source=*,target=/var/lib/postgresql/data)
          word="${word#type=bind,source=}"; echo data > "${word%,target=*}/file" ;;
      esac
    done
    echo 0123456789ab ;;
  "exec kb-trial pg_isready "*) exit "${STUB_READY_RC-0}" ;;
  "exec -i kb-trial psql "*" -f -")
    cat > "$STUB_DIR/loaded.sql"
    # until the test takes the file away, a minute at most
    [ -z "${STUB_HANG-}" ] || touch "$STUB_DIR/hangs"
    for _ in $(seq 600); do [ -f "$STUB_DIR/hangs" ] || break; sleep 0.1; done
    [ -z "${STUB_LOAD_ERROR-}" ] || { printf '%s\n' "$STUB_LOAD_ERROR" >&2; exit 3; } ;;
  "exec kb-trial psql -U kb -d kb -q -c ANALYZE") ;;
  "exec kb-trial psql -U kb -d kb -At -c SELECT "*) cat "$STUB_DIR/counts" ;;
  "logs --tail 5 kb-trial") echo "the database says why" ;;
  "rm -fv kb-trial") rm -f "$made" ;;
  *) echo "docker stub: unexpected argv: $*" >&2; exit 99 ;;
esac
"""

_SYSTEMCTL = r"""#!/usr/bin/env bash
unit="${@: -1}"; unit="${unit%.service}"
case "$*" in
  "--user show -p ActiveState --value kb-"*)
    cat "$STUB_DIR/$unit.state" 2>/dev/null || echo inactive ;;
  *) echo "systemctl stub: unexpected argv: $*" >&2; exit 99 ;;
esac
"""

# "date -d TIME" asks when a timer fires.
_DATE = r"""#!/usr/bin/env bash
[ "$1 ${2:-}" != "-d 00:30" ] || exec /usr/bin/date -d "${STUB_BACKUP_IN-12 hours}" +%s
[ "$1" != -d ] || exec /usr/bin/date -d "${STUB_NIGHT_IN-12 hours}" +%s
exec /usr/bin/date "$@"
"""


class SocketDatabase:
    """The database of a trial: a Unix socket that lets everybody in, as the container's does.

    Every client gets a connection that ``kbcore.db`` opens in this process, so under the test
    guard and in the schema kb_test. The database, user and options that the client asks for are
    read and thrown away: nothing that a trial does can lead anywhere else.
    """

    def __init__(self, path: Path) -> None:
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(path))
        self.server.listen(50)
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.server.shutdown(socket.SHUT_RDWR)
        self.server.close()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                client, _ = self.server.accept()
                threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    @staticmethod
    def _serve(client: socket.socket) -> None:
        with client, contextlib.suppress(OSError):
            size = struct.unpack("!i", client.recv(4, socket.MSG_WAITALL))[0]
            client.recv(size - 4, socket.MSG_WAITALL)
            conn = db.connect()
            try:
                names = (b"server_version", b"client_encoding", b"standard_conforming_strings",
                         b"integer_datetimes", b"DateStyle", b"TimeZone")  # fmt: skip
                hello = b"R" + struct.pack("!ii", 8, 0)
                for name in names:
                    pair = name + b"\0" + (conn.pgconn.parameter_status(name) or b"") + b"\0"
                    hello += b"S" + struct.pack("!i", len(pair) + 4) + pair
                hello += b"K" + struct.pack("!iii", 12, 0, 0)
                client.sendall(hello + b"Z" + struct.pack("!i", 5) + b"I")
                with socket.socket(fileno=os.dup(conn.pgconn.socket)) as real:
                    real.setblocking(True)
                    _relay(client, real)
            finally:
                conn.close()


def git(folder: Path, *args: str) -> str:
    who = ("-c", "user.name=acme", "-c", "user.email=acme@example.com")
    done = subprocess.run(["git", *who, *args], cwd=folder, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _relay(one: socket.socket, other: socket.socket) -> None:
    while True:
        for source in select.select([one, other], [], [])[0]:
            if not (data := source.recv(65536)):
                return
            (other if source is one else one).sendall(data)


class Rig:
    """A server of its own: the home folder, last night's backup, the settings, the stand-ins."""

    def __init__(self, root: Path) -> None:
        self.root, self.home = root, root / "home"
        self.backups, self.settings = self.home / "kb" / "backups", root / "settings"
        self.trial = self.home / "kb" / "trial"
        self.stub, self.bin = root / "stub", root / "bin"
        for folder in (self.backups, self.settings, self.stub, self.bin):
            folder.mkdir(parents=True)
        for name, text in (("docker", _DOCKER), ("systemctl", _SYSTEMCTL), ("date", _DATE)):
            self.stand_in(name, text)
        self.stand_in(
            "power",
            '#!/bin/sh\n[ "$*" = "-m kbworker.powerguard" ] || exit 9\n'
            'echo "${STUB_POWER-unknown}"\n[ "${STUB_POWER-}" = grid ]\n',
        )
        (self.stub / "uptime").write_text("900.00 1200.00\n")
        (self.stub / "live.env").touch()
        self.env = {
            "PATH": f"{self.bin}:/usr/local/bin:/usr/bin:/bin",
            "HOME": str(self.home),
            "STUB_DIR": str(self.stub),
            "KB_ENV_FILE": str(self.stub / "live.env"),
            "KB_TRIAL_UPTIME": str(self.stub / "uptime"),
            "PYTHON_BIN": str(self.bin / "power"),
        }
        (self.stub / "counts").write_text(COUNTS)
        self.write_settings()
        self.dump = self.write_dump("2026-12-24")
        self.write_originals("2026-12-24")

    def stand_in(self, name: str, text: str) -> None:
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def write_settings(self, *lines: str, models: str = "http://127.0.0.1:2") -> None:
        """``models`` is a closed port: a trial in a test must never reach the real model server."""
        text = "\n".join((f"KB_BACKUPS={self.backups}", f"OLLAMA_URL={models}", *lines))
        (self.settings / ".env").write_text(text + "\n")

    def write_dump(self, date: str, text: str = DUMP) -> Path:
        path = self.backups / f"kb-{date}.sql.zst"
        self._compress(text.encode(), path)
        return path

    def write_originals(self, date: str) -> Path:
        folder = self.root / f"raw-{date}"
        for name in ("acme/one.txt", "acme/two.txt", ".uploads/part", ".session-locks/x.lock"):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(name)
        packed = subprocess.run(["tar", "-C", str(folder), "-cf", "-", "."], capture_output=True)
        path = self.backups / f"kb-raw-{date}.tar.zst"
        self._compress(packed.stdout, path)
        return path

    @staticmethod
    def _compress(data: bytes, path: Path) -> None:
        subprocess.run(["zstd", "-q", "-f", "-o", str(path)], input=data, check=True)

    def command(self, *args: str) -> list[str]:
        return ["bash", str(TRIAL), "--settings", str(self.settings), *args]

    def run(self, *args: str, cwd: Path = REPO, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.command(*args), env=self.env | env, cwd=cwd, capture_output=True, text=True,
            timeout=300,
        )  # fmt: skip

    def small_tree(self) -> str:
        """Code whose migration fails at once and that has no services: a trial of it is over in a
        second and has done all of its outer part."""
        tree = self.root / "small"
        for name, text in {
            "docker-compose.yml": "services:\n  db:\n    image: example/pg:16\n",
            "src/kbcore/__init__.py": "",
            "src/kbcore/embed.py": "",
            "src/kbcore/migrate.py": "raise SystemExit(1)\n",
            "src/kbcore/config.py": (
                "class settings:\n    kb_port, kb_rest_port, kb_web_port, kb_token = 1, 2, 3, ''\n"
            ),
        }.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(text)
        git(tree, "init", "-q")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", "small")
        return str(tree)

    def docker_calls(self) -> str:
        log = self.stub / "docker.log"
        return log.read_text() if log.exists() else ""

    def log(self) -> list[str]:
        path = self.trial / "log.txt"
        return path.read_text().splitlines() if path.exists() else []

    def nothing_left(self) -> bool:
        """No container and no folder: what a trial makes is gone."""
        return not (self.stub / "container").exists() and not (self.trial / "run").exists()
