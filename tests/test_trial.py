"""scripts/trial.sh: a copy of the vault from a backup, asked, and thrown away again.

The box, git, zstd and the three services are the real ones. Docker is a stand-in, and the database
behind the copy's socket is the test schema (tests/trial_rig.py). Where only the outer part is in
question, a small tree stands for the code: its migration fails at once, so no service is started.
"""

from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import termios
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from kbcore import db, eval_harness
from kbcore.config import settings
from kbcore.ingest import ingest
from kbworker import eval_sentinel, run_report
from tests.test_box import sealed
from tests.test_mcp_smoke import _OllamaStub
from tests.trial_rig import DUMP, REPO, TRIAL, Rig, SocketDatabase, git

BACKUP = "backups/kb-2026-12-24"
COPY_STARTS = "trial: in the copy: "
TITLES = [f"The gearbox of model {n} is oiled every week" for n in range(4)]


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


@pytest.fixture
def full(kb, rig: Rig):
    """A trial of the real code: four notes lie in the database behind its socket."""
    for n, title in enumerate(TITLES):
        ingest("acme", "decision", title, f"Take oil number {n} for it.")
    server = SocketDatabase(rig.stub / "pg.sock")
    yield rig
    server.close()


def _row(out: str, what: str) -> list[str]:
    """One line of the table: backup, copy, verdict."""
    line = next(line for line in out.splitlines() if line.startswith(f"  {what} "))
    return re.split(r"\s{2,}", line.removeprefix(f"  {what}").strip())


# --- the whole of it ------------------------------------------------------------------------------
SECRET = {
    "KB_DB_PASSWORD": "db-" + "0" * 24,
    "KB_TOKEN": "kbt_" + "0" * 32,
    "GOOGLE_CLIENT_SECRET": "GOCSPX-" + "0" * 28,
    "KB_HOOK_SIGNING_KEY": "/srv/acme/sign.key",
    "KB_PUBLIC_URL": "https://kb.example.com",
    "KB_NOTIFY_URL": "https://ntfy.example.com",
    "KB_NOTIFY_TOPIC": "acme-alerts",
    "KB_RCLONE_CONF_DIR": "/srv/acme/rclone",
    "kb_other_password": "lower-" + "0" * 20,
}


@sealed
def test_a_copy_answers_and_is_gone_afterwards(full):
    names = ("live-file", ".claude/live-file", "kb/live-file")
    for name in names:
        (full.home / name).parent.mkdir(exist_ok=True)
        (full.home / name).write_text("live data")
    ranking = {"KB_ID_LEG_RARE_TOKENS": "true", "KB_ID_LEG_RARE_MAX_DF": "3"}
    given = SECRET | ranking | {"KB_OFFSITE_ENABLED": "true"}
    full.write_settings(*(f"{name}={value}" for name, value in given.items()))
    done = full.run(
        "--no-card",
        "--run",
        "python ~/trial_checks.py && cat .env; cd; find . -name live-file; find kb/raw -type f;"
        "ls /run/kb",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    report, inside = re.split(f"^{COPY_STARTS}.*$", done.stdout, flags=re.M)

    assert _row(report, "notes") == ["3", "3", "ok"]
    assert _row(report, "pieces of text") == ["2", "2", "ok"]
    assert _row(report, "links") == ["0", "0", "ok"]
    assert _row(report, "pieces without a vector") == ["1", "1", "ok"]
    assert _row(report, "originals") == ["2", "2", "ok"]
    assert _row(report, "migrations") == ["0 applied", "ok"]
    assert _row(report, "services answer") == ["3 of 3", "ok"]
    assert _row(report, "closed without the token") == ["yes", "ok"]
    assert _row(report, "open with the token") == ["yes", "ok"]
    assert _row(report, "notes found by title") == ["4 of 4", "ok"]
    assert _row(report, "notes with neighbours") == ["4 of 4", "ok"]
    assert _row(report, "search by meaning") == ["off", "skipped"]
    assert _row(report, "search test") == ["--no-card", "skipped"]
    # The same questions to services that run already: this is how rescue.sh asks.
    assert "ok|services answer||3 of 3\n" in inside
    assert "ok|open with the token||yes\n" in inside
    assert "ok|notes found by title||4 of 4\n" in inside

    # What lies in the copy: the ranking settings, no secret, no way to the phone or to Drive.
    lines = [line for line in inside.splitlines() if re.match(r"\w+=", line)]
    values = dict(line.split("=", 1) for line in lines)
    assert len(lines) == len(values), "no setting stands twice"
    assert ranking.items() <= values.items()
    assert values["KB_OFFSITE_ENABLED"] == "false"
    assert values["KB_NOTIFY_URL"] == values["KB_NOTIFY_TOPIC"] == values["KB_DB_PASSWORD"] == ""
    assert values["KB_TOKEN"].startswith("trial-") and len(values["KB_TOKEN"]) == 54
    assert values["KB_BACKUPS"] == "~/kb/backups" and values["KB_RAW"] == "~/kb/raw"
    assert not {"GOOGLE_CLIENT_SECRET", "KB_HOOK_SIGNING_KEY", "KB_PUBLIC_URL"} & set(values)
    assert not {"KB_RCLONE_CONF_DIR", "kb_other_password"} & set(values)
    assert not [value for value in SECRET.values() if value in inside]
    assert "live-file" not in inside
    assert {"kb/raw/acme/one.txt", "kb/raw/acme/two.txt"} <= set(inside.splitlines())
    assert "tcp-" not in inside, "without the card there is no way to a model server"

    said = report + done.stderr
    assert not [text for text in [*TITLES, *given.values()] if len(text) > 5 and text in said]
    line = r"20\d\d-\d\d-\d\dT[\d:]{8}Z commit=[0-9a-f]+(\+changes)? source=%s minutes=\d+\.\d"
    assert re.fullmatch(line % BACKUP + " verdict=ok", "\n".join(full.log()))
    assert (full.stub / "loaded.sql").read_text() == DUMP
    assert full.nothing_left() and (full.home / "kb" / "live-file").exists()


@sealed
def test_a_branch_is_tried_with_its_own_migration_and_files(full, tmp_path):
    tree = tmp_path / "branch"
    git(tmp_path, "clone", "-q", "-s", str(REPO), str(tree))
    (tree / "migrations" / "999_acme.sql").write_text("CREATE TABLE acme_trial (id int);")
    (tree / "uv.lock").write_text("other packages")
    (tree / "README.md").unlink()
    (tree / ".env").write_text("KB_TOKEN=" + SECRET["KB_TOKEN"])
    try:
        done = full.run("--no-card", "--tree", str(tree), "--run", "ls -A . migrations; cat .env")
        with db.connect() as conn:
            assert conn.execute("SELECT count(*) FROM acme_trial").fetchone()[0] == 0
    finally:
        with db.transaction() as conn:
            conn.execute("DROP TABLE IF EXISTS acme_trial")
            conn.execute("DELETE FROM schema_migrations WHERE version = '999_acme'")
    assert done.returncode == 0, done.stdout + done.stderr
    report, _, inside = done.stdout.partition(COPY_STARTS)
    assert _row(report, "migrations") == ["1 applied", "ok"]
    assert "NOTE: this code asks for other packages" in report
    assert "999_acme.sql" in inside and "README.md" not in inside.split()
    assert SECRET["KB_TOKEN"] not in inside, "a file that git ignores stays outside"
    commit = git(tree, "rev-parse", "--short", "HEAD").strip()
    assert f" commit={commit}+changes " in full.log()[0]


@sealed
def test_a_tracked_env_link_cannot_redirect_the_trial_settings(rig):
    tree = Path(rig.small_tree())
    live = rig.settings / ".env"
    before = live.read_bytes()
    (tree / ".env").symlink_to(live)
    git(tree, "add", "-f", ".env")
    check = "test -f .env && test ! -L .env && grep '^KB_OFFSITE_ENABLED=false$' .env"
    done = rig.run("--no-card", "--tree", str(tree), "--run", check)
    assert live.read_bytes() == before
    assert "KB_OFFSITE_ENABLED=false" in done.stdout.splitlines(), done.stdout + done.stderr


@sealed
def test_with_the_card_the_search_test_and_a_short_night_run_too(full, monkeypatch):
    """The model server is a stand-in outside; the copy reaches it through a socket only."""
    golden = full.settings / "eval" / "golden.yaml"
    golden.parent.mkdir()
    golden.write_text('- q: "oil for a gearbox"\n  expect_substr: ["Take oil number"]\n')
    monkeypatch.setattr(eval_harness, "GOLDEN_PATH", golden)
    counts: dict = {}
    eval_sentinel.run_sentinel(counts)
    run_report._write_report(counts)  # what the live vault measured in its last night

    models = ThreadingHTTPServer(("127.0.0.1", 0), _OllamaStub)
    Thread(target=models.serve_forever, daemon=True).start()
    full.write_settings(models=f"http://127.0.0.1:{models.server_port}")
    # In the box the pass takes the lock of the schema "public": in the live database, where the
    # test schema can lie too, that is the lock of the real night.
    night = [] if settings.db_url.rstrip("/").endswith("/kb") else ["--night", "10"]
    try:
        done = full.run(*night, "--run", "ls -A /run/kb /run/kb/db")
    finally:
        models.shutdown()
        models.server_close()
    assert _row(done.stdout, "search by meaning") == ["on", "ok"], done.stdout + done.stderr
    assert _row(done.stdout, "search test, hit@5") == ["1.0000", "1.0000", "ok"]
    assert _row(done.stdout, "search test, MRR") == ["1.0000", "1.0000", "ok"]
    sockets = done.stdout.partition(COPY_STARTS)[2]
    assert sockets.endswith("/run/kb:\ndb\ntcp-11434\n\n/run/kb/db:\n.s.PGSQL.5432\n"), sockets
    assert "/run/sock/db,target=/var/run/postgresql " in full.docker_calls(), "all it sees of them"
    assert "oil for a gearbox" not in done.stdout + done.stderr
    if night:
        assert re.fullmatch(r"\d+ of \d+ steps", _row(done.stdout, "short night")[0]), done.stdout
    assert full.nothing_left()


# --- the outer part, with a small tree ------------------------------------------------------------
@sealed
def test_the_card_stays_with_the_night_while_a_backup_runs(rig):
    """And counts that differ from the file fail the trial."""
    (rig.stub / "kb-backup.state").write_text("activating\n")
    (rig.stub / "counts").write_text(
        (rig.stub / "counts").read_text().replace("items=3", "items=2")
    )
    done = rig.run("--tree", rig.small_tree(), "--run", "ls /run/kb; cat .env")
    assert done.returncode == 1
    assert _row(done.stdout, "search test") == ["kb-backup is activating", "skipped"]
    assert "tcp-" not in done.stdout.partition(COPY_STARTS)[2]
    assert _row(done.stdout, "notes") == ["3", "2", "failed"]
    assert _row(done.stdout, "links") == ["0", "0", "ok"]
    assert "NOT ok: notes, migrations." in done.stdout
    assert rig.log()[0].endswith(" minutes=- verdict=failed: notes, migrations")
    assert rig.nothing_left()


@sealed
def test_the_counts_of_the_backup_are_used_when_they_belong_to_the_file(rig):
    beside = Path(f"{rig.dump}.counts")
    counted = "items=9\nchunks=2\nrelations=0\nchunks_null_embedding=1\nitems_max=20\n"
    beside.write_text(counted)
    originals = rig.backups / "kb-raw-2026-12-24.tar.zst.counts"
    originals.write_text("raw_files=9\n")
    tree = rig.small_tree()
    out = rig.run("--no-card", "--tree", tree).stdout
    assert _row(out, "notes") == ["9", "3", "failed"], "the numbers beside the dump count"
    assert _row(out, "originals") == ["9", "2", "failed"], "seven were lost on the way"
    assert "NOT ok: notes, originals, migrations." in out
    for path in (beside, originals):
        os.utime(path, (1, 1))
    out = rig.run("--no-card", "--tree", tree).stdout
    assert _row(out, "notes") == ["3", "3", "ok"], "older than the dump: the file itself is counted"
    assert _row(out, "originals") == ["2", "2", "ok"]
    assert beside.read_text() == counted


@sealed
def test_a_backup_named_by_hand_and_none_of_the_originals(rig):
    other = rig.write_dump("2026-12-20")
    away = rig.root / "drive"
    away.mkdir()
    named = away / other.name
    other.rename(named)
    done = rig.run("--no-card", "--tree", rig.small_tree(), "--dump", str(named))
    assert _row(done.stdout, "originals") == ["no file of that date", "skipped"]
    assert " source=drive/kb-2026-12-20 " in rig.log()[0] and named.exists()


@sealed
@pytest.mark.parametrize("where", ["another disk", "a link"])
def test_a_backup_that_lies_somewhere_else(rig, where):
    """Named from where the caller stands. A file on another disk can only be pointed at."""
    names = [rig.dump.name, f"kb-raw-{rig.dump.name[3:13]}.tar.zst"]
    away = rig.root / "away"
    if where == "another disk":
        rig.stand_in("ln", '#!/bin/sh\n[ "$1" = -s ] || exit 1\nexec /usr/bin/ln "$@"\n')
        rig.backups.rename(away)
    else:
        away.mkdir()
        for name in names:
            (away / name).symlink_to(Path("..", "home", "kb", "backups", name))
    named = ("--dump", names[0], "--raw", names[1])
    done = rig.run("--no-card", "--tree", rig.small_tree(), *named, cwd=away)
    assert "NOT ok: migrations." in done.stdout, done.stdout + done.stderr
    assert _row(done.stdout, "notes") == ["3", "3", "ok"]
    assert _row(done.stdout, "originals") == ["2", "2", "ok"]


@sealed
def test_a_command_in_the_address_of_a_model_server_is_not_run(rig):
    """offsite_proof.sh hands in settings that lay on Drive."""
    rig.write_settings(models="http://$(cd; touch run-outside)")
    done = rig.run("--tree", rig.small_tree(), "--run", "ls /run/kb")
    assert _row(done.stdout, "notes") == ["3", "3", "ok"], done.stdout + done.stderr
    assert not (rig.home / "run-outside").exists()
    assert "tcp-" not in done.stdout.partition(COPY_STARTS)[2]


NOT_WHOLE = DUMP[: DUMP.index("2\tb")]


@pytest.mark.parametrize("fault", ["the file is cut", "the text ends early", "an error in it"])
def test_a_dump_that_breaks_off_ends_the_trial(rig, fault):
    env = {}
    if fault == "the file is cut":
        rig.dump.write_bytes(rig.dump.read_bytes()[:-20])
    elif fault == "the text ends early":  # psql takes it for a short table and reports nothing
        rig.write_dump("2026-12-24", NOT_WHOLE)
    else:
        env["STUB_LOAD_ERROR"] = (
            "psql:<stdin>:7: ERROR:  extra data after last expected column\n"
            f'CONTEXT:  COPY items, line 1: "{TITLES[0]}"'
        )
    done = rig.run("--no-card", **env)
    said = "the dump is not whole" if "early" in fault else "the dump does not load"
    assert done.returncode == 1 and f"FAILED — {said}" in done.stderr, done.stderr
    assert ("extra data" in done.stderr) == bool(env) and TITLES[0] not in done.stderr
    assert rig.log()[0].endswith(f" minutes=- verdict=failed: {said}")
    assert rig.nothing_left()


def test_a_dump_of_another_database_ends_the_trial(rig):
    """It loads and is whole, but the tables of a vault are not in it."""
    (rig.stub / "counts").unlink()
    done = rig.run("--no-card")
    said = "the database does not hold the tables of a vault"
    assert done.returncode == 1 and f"FAILED — {said}" in done.stderr
    assert rig.log()[0].endswith(f" verdict=failed: {said}") and rig.nothing_left()


def test_a_database_that_does_not_come_up_ends_the_trial(rig):
    rig.stand_in("sleep", "#!/bin/sh\n")
    done = rig.run("--no-card", STUB_READY_RC="1")
    assert done.returncode == 1 and "the database does not come up" in done.stderr
    assert "the database says why" in done.stderr and rig.nothing_left()


def _heed_signals() -> None:
    """A test run in the background ignores SIGINT, one under nohup SIGHUP, and so would everything
    it starts."""
    for name in (signal.SIGINT, signal.SIGHUP):
        signal.signal(name, signal.SIG_DFL)


def _started(rig: Rig) -> subprocess.Popen:
    """A trial that hangs while it loads the dump."""
    proc = subprocess.Popen(
        rig.command("--no-card"),
        env=rig.env | {"STUB_HANG": "1"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        preexec_fn=_heed_signals,
    )
    for _ in range(600):
        if (rig.stub / "hangs").exists():
            return proc
        time.sleep(0.1)
    proc.kill()
    raise AssertionError("the trial never came to the load")


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_a_trial_that_is_stopped_takes_everything_away(rig, name):
    proc = _started(rig)
    assert (rig.trial / "run" / "db" / "file").exists()
    proc.send_signal(getattr(signal, name))
    assert proc.wait(timeout=60) == 128 + getattr(signal, name)
    assert rig.nothing_left() and rig.log()[0].endswith(" verdict=cut off")


def test_what_a_killed_trial_left_is_removed_by_the_next_command(rig):
    proc = _started(rig)
    proc.kill()
    proc.wait()
    assert not rig.nothing_left(), "nobody was there to clean up"
    done = rig.run("--clean")
    assert (done.returncode, done.stderr) == (0, "") and rig.nothing_left()
    assert rig.log() == [], "only a trial writes into the log"
    assert rig.dump.exists()


@sealed
def test_ctrl_c_in_the_shell_of_the_copy_ends_only_the_command_there(rig):
    """The box cuts the shell off from the terminal, so the shell needs one of its own."""
    outer, inner = pty.openpty()

    def own_terminal() -> None:
        _heed_signals()
        os.setsid()
        fcntl.ioctl(inner, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(
        rig.command("--no-card", "--tree", rig.small_tree(), "--run", "bash --norc"),
        env=rig.env | {"TERM": "dumb"},
        stdin=inner,
        stdout=inner,
        stderr=inner,
        preexec_fn=own_terminal,
    )
    os.close(inner)
    seen = ""

    def until(text: str) -> None:
        nonlocal seen
        deadline = time.monotonic() + 60
        while text not in seen:
            assert time.monotonic() < deadline and select.select([outer], [], [], 60)[0], seen
            seen += os.read(outer, 4096).decode(errors="replace")

    try:
        until("bash-")
        # The command itself says that it is in front: a shell may miss a Ctrl-C before that.
        os.write(outer, b"bash -c 'echo in it $((40+2)); exec sleep 1000'\n")
        until("in it 42")
        seen = ""
        os.write(outer, b"\x03")
        until("bash-")
        os.write(outer, b"echo still there $((40+3)); exit 0\n")
        until("still there 43")
        assert (rig.trial / "run").exists()
        until("never said")  # a terminal without anybody at the other end reads as an error
    except OSError:
        pass
    finally:
        os.close(outer)
        try:
            code = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()  # the box ends with it
            raise
    assert code == 1, "the small tree fails its checks"
    assert rig.log()[0].endswith(" verdict=failed: migrations") and rig.nothing_left()


# --- what it refuses ------------------------------------------------------------------------------
def _refused(rig: Rig, said: str, *args: str, **env: str) -> None:
    calls = rig.docker_calls().count("\nrun ")
    done = rig.run(*args, **env)
    assert done.returncode == 2 and "REFUSED — " in done.stderr and said in done.stderr, done.stderr
    assert rig.docker_calls().count("\nrun ") == calls and rig.log() == []


def test_a_folder_that_no_trial_has_made_is_never_deleted(rig):
    precious = rig.trial / "run" / "precious"
    precious.parent.mkdir(parents=True)
    precious.write_text("not ours")
    _refused(rig, "no trial has made it")
    _refused(rig, "no trial has made it", "--clean")
    assert precious.read_text() == "not ours"


def test_a_container_of_somebody_else_is_never_removed(rig):
    for label in ("", "/home/other/kb/trial"):
        (rig.stub / "container").write_text(f"{label}\n")
        _refused(rig, "a container kb-trial exists")
        _refused(rig, "a container kb-trial exists", "--clean")
        assert (rig.stub / "container").exists()
    assert "rm " not in rig.docker_calls()


def test_a_container_that_came_in_between_is_not_removed_either(rig):
    """Somebody else has taken the name after the trial had looked."""
    done = rig.run("--no-card", STUB_NAME_TAKEN="1")
    assert done.returncode == 1 and "the database container does not start" in done.stderr
    assert (rig.stub / "container").exists() and "rm " not in rig.docker_calls()
    assert not (rig.trial / "run").exists()


def test_two_trials_at_the_same_time_are_refused(rig):
    rig.trial.mkdir()
    with (rig.trial / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _refused(rig, "another trial is running")
        _refused(rig, "another trial is running", "--clean")


def test_whatever_is_missing_is_said_before_anything_is_made(rig, tmp_path):
    away = str(tmp_path / "away")
    for said, *args in (
        ("--tree is not a git work tree", "--tree", str(rig.settings)),
        ("there is no .env in", "--settings", str(rig.home)),
        ("there is no dump", "--dump", away),
        ("there is no file", "--raw", away),
        ("--dump needs a value", "--dump"),
        ("unknown argument '--live'", "--live"),
    ):
        _refused(rig, said, *args)
    (tmp_path / "other").mkdir()
    git(tmp_path / "other", "init", "-q")
    _refused(rig, "is not the vault's code", "--tree", str(tmp_path / "other"))
    _refused(rig, "docker does not answer", STUB_DOCKER_RC="1")
    for path in rig.backups.iterdir():
        path.unlink()
    _refused(rig, "there is no dump")
    assert not (rig.trial / "run").exists()


def test_a_missing_program_and_a_full_disk_are_said(rig):
    few = rig.root / "few"
    few.mkdir()
    for tool in ("bash", "date", "dirname", "git", "id", "awk", "tar", "zstd", "docker", "flock"):
        (few / tool).symlink_to(shutil.which(tool, path=rig.env["PATH"]))
    _refused(rig, "bwrap is missing (docs/INSTALL.md, step 8)", PATH=str(few))
    rig.stand_in("df", "#!/bin/sh\necho Avail; echo 1000\n")
    _refused(rig, "a trial needs 1 GB free")


def test_a_short_night_waits_for_the_real_one(rig):
    for minutes in ("9", "241", "ten", "-20"):
        _refused(rig, "--night takes 10 to 240 minutes", "--night", minutes)
    _refused(rig, "--night needs the card", "--night", "10", "--no-card")
    _refused(
        rig, "--night 20 could still run at 00:30", "--night", "20", STUB_BACKUP_IN="10 minutes"
    )
    _refused(
        rig, "--night 10 could still run at 00:45", "--night", "10", STUB_NIGHT_IN="39 minutes"
    )
    for unit in ("kb-consolidate", "kb-consolidate-boot", "kb-backup", "kb-backup-local"):
        (rig.stub / f"{unit}.state").write_text("activating\n")
        _refused(rig, f"--night has to wait: {unit} is activating", "--night", "10")
        (rig.stub / f"{unit}.state").unlink()
    assert not (rig.trial / "run").exists()


def test_a_short_night_checks_the_power_and_start_of_the_live_machine(rig):
    args = ("--night", "10", "--dump", "absent")
    live = rig.stub / "live.env"
    live.write_text("KB_STATE_DIR=~/state\nKB_POWER_DB=power.db\n")
    marker = rig.home / "state/battery-pause.json"
    marker.parent.mkdir()
    marker.touch()
    _refused(rig, "waiting for the grid", *args, STUB_POWER="grid")
    marker.unlink()
    _refused(rig, "on battery", *args, STUB_POWER="battery")
    _refused(rig, "power is unknown", *args)
    _refused(rig, "there is no dump", *args, STUB_POWER="grid")
    live.write_text("KB_POWER_DB=\n")
    rig.write_settings("KB_POWER_DB=other.db")
    _refused(rig, "there is no dump", *args)
    (rig.stub / "uptime").write_text("899.99 1200.00\n")
    _refused(rig, "15 minutes", *args)
    _refused(rig, "there is no dump", "--no-card", "--dump", "absent", STUB_POWER="battery")


# --- what stands in the scripts -------------------------------------------------------------------
def test_the_scripts_name_nothing_of_the_live_vault():
    for name in ("trial.sh", "trial_checks.py", "box.sh"):
        text = (REPO / "scripts" / name).read_text()
        for live in ("kb-db", "5433", "docker compose", "docker-compose up", "--publish", "kbdata"):
            assert live not in text, f"{name} names {live}"
    starts = re.search(r"^docker run .*?>/dev/null", TRIAL.read_text(), re.M | re.S)[0]
    assert "--network none" in starts and not re.search(r"\s-(p|P|-publish)\b", starts)
    assert '--label "kb.trial=${TRIAL_DIR}"' in starts


# The program as it stood in scripts/backup.sh before it got a file of its own.
_BEFORE = r"""
  /^COPY public\.(items|chunks|relations) \(/ {
    tbl = $2; sub(/^public\./, "", tbl); incopy = 1
    embidx = 0
    if (tbl == "chunks") {
      # column list between the parens, e.g. COPY public.chunks (id, item_id, embedding, ...)
      cols = $0; sub(/^[^(]*\(/, "", cols); sub(/\).*$/, "", cols)
      n = split(cols, a, /, */)
      for (i = 1; i <= n; i++) if (a[i] == "embedding") embidx = i
    }
    next
  }
  incopy && /^\\\.$/ { incopy = 0; next }
  incopy {
    rows[tbl]++
    if (tbl == "chunks" && embidx > 0) { split($0, f, "\t"); if (f[embidx] == "\\N") nullemb++ }
  }
  END {
    printf "items=%d\nchunks=%d\nrelations=%d\nchunks_null_embedding=%d\n", \
      rows["items"], rows["chunks"], rows["relations"], nullemb
  }"""


def test_a_dump_is_counted_as_the_backup_counted_it_before(rig):
    def counted(*program: str) -> str:
        done = subprocess.run(["awk", *program], input=DUMP, capture_output=True, text=True)
        return done.stdout

    now = counted("-f", str(REPO / "scripts" / "dump_counts.awk"))
    before = counted(_BEFORE)
    assert before == (rig.stub / "counts").read_text()
    assert now == before + "items_max=3\n"
    assert (
        'awk -f "${REPO_DIR}/scripts/dump_counts.awk"'
        in (REPO / "scripts" / "backup.sh").read_text()
    )


def test_the_help_is_the_head_of_the_script(rig):
    done = rig.run("--help")
    assert done.returncode == 0 and done.stdout.startswith("trial.sh — ")
    for flag in ("--tree", "--dump", "--raw", "--settings", "--no-card", "--night", "--run"):
        assert f"  {flag} " in done.stdout
    assert not rig.trial.exists()
