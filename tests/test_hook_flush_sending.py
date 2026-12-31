"""What the flush hook and its sweep decide around one upload.

* a finished sweep holds the hooks' next one back for ``KB_SWEEP_INTERVAL``;
* the home folder's name gives way to the session's repository, as long as nothing was sent;
* nobody else can read the raw text while it is sent;
* a refused upload says why, and a refused token names the call to make;
* a seed says how far it moves the checkpoint, and no text calls a low one cheap;
* a checkpoint that cannot be read is refused, never taken for 0.

Everything below RUNS the shipped scripts under a throwaway HOME; the KB is a local stub, or the
real REST app where its own rules matter.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from kbcore import principals
from kbcore.config import settings
from kbcore.db import connect
from kbcore.ingest import ingest
from kbrest.server import build_app
from tests.test_capture_funnel import (
    BACKFILL,
    BRIEF,
    FAKE_PROJECT_TOKEN,
    FLUSH,
    MCPCALL,
    REPO,
    SHIPPED,
    _connector_home,
    _hook_home,
    _Recorder,
    _run_hook,
    _shadow_jq,
    requires_curl,
    requires_git,
)
from tests.test_session_mail_client import _serving

SID = "5e4d1a90-0000-4000-8000-000000000081"
NEWER = "2099-01-01T00:00:00.000Z"  # newer than any trust stamp: sent from 0


def _state(home: Path) -> Path:
    state = home / ".claude" / "hooks" / "state"
    state.mkdir(parents=True, exist_ok=True)
    return state


def _log(home: Path) -> str:
    log = home / ".claude" / "hooks" / "flush-session.log"
    return log.read_text(errors="replace") if log.exists() else ""


def _event(transcript: Path, cwd: Path, ev: str) -> dict:
    return {
        "transcript_path": str(transcript),
        "cwd": str(cwd),
        "session_id": SID,
        "hook_event_name": ev,
    }


# ---------------------------------------------------------------------------
# The sweep that every turn started again
# ---------------------------------------------------------------------------


def _counted_sweep(home: Path) -> tuple[Path, Path]:
    """The hook as it is installed, beside a sweep that is the REAL one and only
    counts its starts first. -> (the hook, the file with one line per start, which also
    says if the sweep may not make a token)."""
    hooks = home / ".claude" / "hooks"
    hook = hooks / "flush-session-to-kb.sh"
    hook.write_bytes(FLUSH.read_bytes())
    runs = home / "sweep-runs"
    runs.touch()
    (hooks / "kb-flush-backfill.sh").write_text(
        "#!/usr/bin/env bash\n# it understands --auto\n"
        f'printf "%s\\n" "$*${{KB_FLUSH_NO_MINT:+ no token}}" >>"{runs}"\n'
        f'exec bash "{BACKFILL}" "$@"\n'
    )
    return hook, runs


def _closed_stop(hook: Path, home: Path, transcript: Path, runs: Path, want: int) -> int:
    """One turn's end behind a closed gate -> how many sweeps had started afterwards.
    It waits for ``want`` of them AND for each to be over, then a moment longer for
    one that should not have started."""
    res = _run_hook(hook, _event(transcript, transcript.parent, "Stop"), home)
    assert res.returncode == 0 and res.stdout == "", (res.stdout, res.stderr)
    state = _state(home)
    deadline = time.time() + 30
    while time.time() < deadline:
        if len(runs.read_text().splitlines()) >= want and not (state / ".sweep.trigger").exists():
            break
        time.sleep(0.1)
    time.sleep(1.0)
    return len(runs.read_text().splitlines())


def test_a_finished_sweep_holds_the_next_one_back_for_the_interval(tmp_path: Path):
    """A finished --auto deletes the trigger stamp that limits it, so the next turn
    found none and walked every transcript again: hundreds of processes a turn, and
    six failed runs (STALLED, then six hours of silence) within minutes."""
    home = _hook_home(tmp_path)
    hook, runs = _counted_sweep(home)
    (home / ".claude" / "kb-flush.env").write_text(
        f"KB_REST_URL=http://127.0.0.1:9\nKB_TOKEN={FAKE_PROJECT_TOKEN}\n"
    )
    work = home / ".claude" / "projects" / "-work"
    work.mkdir(parents=True)
    transcript = work / f"{SID}.jsonl"
    transcript.write_text(f'{{"type":"user","timestamp":"{NEWER}","cwd":"{tmp_path}"}}\n')
    last = _state(home) / ".sweep-last"

    assert _closed_stop(hook, home, transcript, runs, 1) == 1, _log(home)
    assert last.exists() and not (_state(home) / ".sweep.trigger").exists(), (
        "the run neither finished nor deleted its trigger: the turns below would prove nothing"
    )
    for turn in (2, 3):
        assert _closed_stop(hook, home, transcript, runs, 1) == 1, f"turn {turn} swept again"

    now = time.time()
    os.utime(last, (now - 1801, now - 1801))  # the default interval has passed
    assert _closed_stop(hook, home, transcript, runs, 2) == 2, "the sweep never came back"
    # A clock that was a day ahead once must not turn the sweep off for a day.
    os.utime(last, (now + 86400, now + 86400))
    assert _closed_stop(hook, home, transcript, runs, 3) == 3, "a future record blocks the sweep"
    # Nor must the trigger of a run that was cut off then: nobody else deletes it.
    os.utime(last, (now - 1801, now - 1801))
    trigger = _state(home) / ".sweep.trigger"
    trigger.touch()
    os.utime(trigger, (now + 86400, now + 86400))
    assert _closed_stop(hook, home, transcript, runs, 4) == 4, "a future trigger blocks the sweep"
    # Stop itself must not make a token. Its sweep took that over, and put it off for good.
    assert set(runs.read_text().splitlines()) == {"--auto"}


@pytest.mark.parametrize(
    ("age", "goes_on", "ran"),
    [(86400, False, True), (30, False, False), (-86400, False, True)]
    + [(86400, True, False), (-86400, True, False)],
    ids=["old", "fresh", "ahead", "old, goes on", "ahead, goes on"],
)
def test_a_sweep_that_was_cut_off_blocks_the_next_one_for_a_while_only(
    tmp_path: Path, monkeypatch, age: int, goes_on: bool, ran: bool
):
    """Without flock (Git Bash, macOS) its lock is a folder, and that stays behind. It counts for
    some minutes, because a child of the dead run may still send. One that was made while the
    clock was a day ahead counted for a day. A sweep that goes on keeps its lock, whatever time
    that has."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for folder in reversed(os.environ["PATH"].split(":")):
        for tool in Path(folder).glob("*"):
            (tools / tool.name).unlink(missing_ok=True)
            (tools / tool.name).symlink_to(tool)
    (tools / "flock").unlink(missing_ok=True)
    monkeypatch.setenv("PATH", str(tools))
    home = _hook_home(tmp_path)
    hook, _ = _counted_sweep(home)
    (home / ".claude" / "kb-flush.env").write_text(
        f"KB_REST_URL=http://127.0.0.1:9\nKB_TOKEN={FAKE_PROJECT_TOKEN}\n"
    )
    _grow(home, tmp_path)
    maker = subprocess.Popen(["sleep", "300"])
    if not goes_on:
        maker.kill()
        maker.wait()
    lock = _state(home) / ".sweep.lock.d"
    lock.mkdir()
    (lock / "pid").write_text(str(maker.pid))
    then = time.time() - age
    os.utime(lock, (then, then))
    try:
        done = _run_hook(hook.with_name("kb-flush-backfill.sh"), "", home, args=("--auto",))
    finally:
        maker.kill()
        maker.wait()
    assert done.returncode == (0 if ran else 3), done.stdout + done.stderr
    assert (_state(home) / ".sweep-last").exists() is ran and lock.exists() is not ran


# ---------------------------------------------------------------------------
# The session that kept the home folder's name
# ---------------------------------------------------------------------------

HOME_TOKEN = "kbg_" + "h" * 43


@pytest.fixture
def place() -> Iterator[Path]:
    """The hook never names a project after a repository under /tmp, where tmp_path is."""
    with tempfile.TemporaryDirectory(dir="/var/tmp", prefix="kb-test-") as folder:
        yield Path(folder)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _home(place: Path, url: str, **tokens: str) -> Path:
    """A machine named "owner" with one token per project and no shared one."""
    home = place / "owner"
    (home / ".claude" / "hooks" / "state").mkdir(parents=True)
    (home / ".claude" / "kb-flush.env").write_text(f"KB_REST_URL={url}\n")
    _tokens(home, **tokens)
    return home


def _tokens(home: Path, **tokens: str) -> None:
    (home / ".claude" / "kb-tokens.env").write_text(
        "".join(f"KB_TOKEN_{name}={value}\n" for name, value in tokens.items()) or "# none\n"
    )


def _grow(home: Path, cwd: Path, records: int = 5) -> Path:
    """The session's transcript, ``records`` longer, each written in ``cwd``."""
    path = home / ".claude" / "projects" / "-owner" / f"{SID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for i in range(records):
            fh.write(json.dumps({"timestamp": NEWER, "cwd": str(cwd), "i": i, "t": "x" * 40}))
            fh.write("\n")
    return path


def _fire(home: Path, transcript: Path, cwd: Path, ev: str = "PreCompact", **env: str) -> None:
    res = _run_hook(
        FLUSH,
        _event(transcript, cwd, ev),
        home,
        {
            "KB_FLUSH_FOREGROUND": "1",
            "KB_SWEEP_INTERVAL": "0",
            "KB_FLUSH_CURL_RETRY": "0",
            "KB_REPO": "/nonexistent",
            **env,
        },
    )
    assert res.returncode == 0 and res.stdout == "", (res.stdout, res.stderr)


def _pin(home: Path) -> str:
    return (_state(home) / f"{SID}.project").read_text().rstrip("\n")


def _offset(home: Path) -> str | None:
    path = _state(home) / f"{SID}.offset"
    return path.read_text() if path.exists() else None


@requires_curl
@requires_git
def test_the_home_folders_name_gives_way_to_the_repository_until_something_is_sent(place: Path):
    """Claude is started in the home folder, the first turn fires there and finds no
    token for that name: nothing is sent. The name was kept for good, so a session
    that then worked in a repository WITH a token was never captured."""
    acme, globex = _repo(place / "work" / "acme"), _repo(place / "work" / "globex")
    with _Recorder() as rec:
        home = _home(place, rec.url, ACME=FAKE_PROJECT_TOKEN)
        transcript = _grow(home, home)
        _fire(home, transcript, home)
        assert (_pin(home), _offset(home)) == ("owner\tfiring", None), _log(home)
        assert "flush owner NEEDS TOKEN" in _log(home) and rec.requests == []

        _grow(home, acme)
        _fire(home, transcript, acme)
        assert _pin(home) == "acme\tgitfirst", _log(home)
        (request,) = rec.requests
        assert request["payload"]["project"] == "acme"
        assert request["bearer"] == f"Bearer {FAKE_PROJECT_TOKEN}"
        assert _offset(home) == str(transcript.stat().st_size), "not the whole session"

        # Sent once, the name is final: another folder never splits the session.
        _grow(home, globex)
        _fire(home, transcript, globex)
        assert _pin(home) == "acme\tgitfirst"
        assert {r["payload"]["project"] for r in rec.requests} == {"acme"}

    # The first refusal is over: the session's own success clears it in the next brief.
    start = {"hook_event_name": "SessionStart", "source": "startup", "cwd": str(acme)}
    (home / ".claude" / "kb-flush.env").write_text("# no transport: the log only\n")
    res = _run_hook(BRIEF, start, home)
    assert res.returncode == 0 and "NEEDS TOKEN" not in res.stdout, res.stdout


@requires_curl
@requires_git
@pytest.mark.parametrize(
    ("mcp", "refusal"), [(False, 401), (True, 401), (False, 400)], ids=["401", "mcp-401", "400"]
)
@pytest.mark.parametrize(
    ("answers", "name"),
    [((0, 0), "acme\tgitfirst"), ((502, 0), "owner\tfiring"), ((0, 502), "owner\tfiring")],
    ids=["twice", "after-a-502", "before-a-502"],
)
def test_what_is_refused_at_the_door_was_not_taken_so_the_name_stays_open(
    place: Path, answers: tuple[int, int], name: str, mcp: bool, refusal: int
):
    """The machine still carries a shared token that the KB refuses (401), or that may not write
    to a project with the home folder's name (400). So a firing in the home folder is a real
    upload and leaves a checkpoint of 0. Both are said before anything is stored: nothing was
    taken, and the name may change. After any other answer the KB may have the text, and a
    refusal later does not take that back."""
    home = _home(place, "", ACME=FAKE_PROJECT_TOKEN)
    cfg = home / ".claude" / "kb-flush.env"
    transcript = _grow(home, home)
    for answer in answers:
        status = answer or refusal
        with _Refusing((status, "{}"), handshake=401 if status == 401 else 200) as kb:
            where = f"KB_MCP_URL={kb.url}/mcp" if mcp else f"KB_REST_URL={kb.url}"
            cfg.write_text(f"{where}\nKB_TOKEN={HOME_TOKEN}\n")
            _fire(home, transcript, home)
            assert kb.requests and _pin(home) == "owner\tfiring", _log(home)
            assert _offset(home) == "0", _log(home)
    acme, globex = _repo(place / "work" / "acme"), _repo(place / "work" / "globex")
    with _Recorder() as rec:
        cfg.write_text(f"KB_REST_URL={rec.url}\nKB_TOKEN={HOME_TOKEN}\n")
        for folder in (acme, globex):  # the first of them is sent, and makes the name final
            _grow(home, folder)
            _fire(home, transcript, folder)
            assert _pin(home) == name, _log(home)
        assert {r["payload"]["project"] for r in rec.requests} == {name.split("\t")[0]}
        assert _offset(home) == str(transcript.stat().st_size)


@requires_curl
@requires_git
def test_the_kb_stores_nothing_of_what_it_refuses(kb, monkeypatch, place: Path):
    """The same with the real KB. A person who works with the owner has one token for the whole
    machine, and it may write to acme only."""
    monkeypatch.setattr(settings, "kb_token", "kbtest-" + "0" * 32)
    monkeypatch.setattr(settings, "kb_bind", "127.0.0.1")
    ingest("acme", "note", "seed", "seed body")
    token = principals.create_principal("ada", kind="token", role="contributor")[1]
    principals.grant("ada", "acme", rw=True)

    def stored() -> list[tuple[str, str]]:
        with connect() as conn:
            return conn.execute("SELECT project, content FROM ingest_queue ORDER BY id").fetchall()

    with _serving(build_app()) as url:
        home = _home(place, url)
        (home / ".claude" / "kb-flush.env").write_text(f"KB_REST_URL={url}\nKB_TOKEN={token}\n")
        transcript = _grow(home, home)
        _fire(home, transcript, home)
        assert "(400: project 'owner' is not writable" in _log(home) and stored() == []

        acme = _repo(place / "work" / "acme")
        _grow(home, acme)
        _fire(home, transcript, acme)
        assert _pin(home) == "acme\tgitfirst", _log(home)
        assert stored() == [("acme", transcript.read_text())], "the whole session, once"


@requires_curl
@requires_git
def test_a_seed_makes_the_name_final(place: Path):
    """The owner's number says that the KB has text of this session, under the name it has."""
    acme = _repo(place / "work" / "acme")
    with _Refusing((401, "{}")) as kb:
        home = _home(place, kb.url, OWNER=HOME_TOKEN, ACME=FAKE_PROJECT_TOKEN)
        transcript = _grow(home, home)
        _fire(home, transcript, home)
        assert (_state(home) / f"{SID}.unsent").exists(), _log(home)
        assert _seed(home, "current").returncode == 0
        _grow(home, acme)
        _fire(home, transcript, acme)
    assert _pin(home) == "owner\tfiring", _log(home)


@requires_curl
@requires_git
def test_a_name_something_was_sent_under_never_changes(place: Path):
    acme = _repo(place / "work" / "acme")
    with _Recorder() as rec:
        home = _home(place, rec.url, ACME=FAKE_PROJECT_TOKEN, OWNER=HOME_TOKEN)
        transcript = _grow(home, home)
        _fire(home, transcript, home)
        assert _pin(home) == "owner\tfiring" and len(rec.requests) == 1, _log(home)
        _grow(home, acme)
        _fire(home, transcript, acme)
        assert _pin(home) == "owner\tfiring"
        assert [r["payload"]["project"] for r in rec.requests] == ["owner", "owner"]
        assert _offset(home) == str(transcript.stat().st_size)


@requires_curl
@requires_git
def test_a_folder_without_git_keeps_its_own_name(place: Path):
    """A work folder without git, with repositories in it, is a project of its own. Its first
    turn asked for a token of that name; the owner added it, the session had meanwhile looked
    into one of the repositories, and a name that was still open went to that one."""
    work = place / "work" / "acme"
    api = _repo(work / "api")
    with _Recorder() as rec:
        home = _home(place, rec.url)
        transcript = _grow(home, work)
        _fire(home, transcript, work)
        assert (_pin(home), _offset(home)) == ("acme\tfiring", None), _log(home)
        _tokens(home, ACME=FAKE_PROJECT_TOKEN)
        _grow(home, api)
        _fire(home, transcript, api)
        assert _pin(home) == "acme\tfiring", _log(home)
        assert [r["payload"]["project"] for r in rec.requests] == ["acme"], _log(home)
        assert _offset(home) == str(transcript.stat().st_size)


@requires_curl
@requires_git
def test_two_firings_at_once_do_not_split_the_session(place: Path):
    """The first one is about to send under the home folder's name when a second one finds the
    repository and stores that name. What is sent first decides."""
    acme = _repo(place / "work" / "acme")
    binp = place / "bin"
    binp.mkdir()
    with _Recorder() as rec:
        home = _home(place, rec.url, OWNER=HOME_TOKEN, ACME=FAKE_PROJECT_TOKEN)
        # mktemp runs right before the first upload: the moment of the second firing.
        (binp / "mktemp").write_text(
            f"#!/usr/bin/env bash\nprintf 'acme\\tgitfirst\\n' >'{_state(home)}/{SID}.project'\n"
            f'exec {shutil.which("mktemp")} "$@"\n'
        )
        (binp / "mktemp").chmod(0o755)
        transcript = _grow(home, home)
        _fire(home, transcript, home, PATH=f"{binp}:{os.environ['PATH']}")
        assert _pin(home) == "owner\tfiring", _log(home)
        _grow(home, acme)
        _fire(home, transcript, acme)
        assert [r["payload"]["project"] for r in rec.requests] == ["owner", "owner"], _log(home)
        assert _offset(home) == str(transcript.stat().st_size)


@requires_curl
@requires_git
def test_a_later_look_never_trades_a_repository_for_the_home_folder(place: Path):
    """The session enters its repository only after the records the pin reads, so its
    name comes from the folder of a live firing. The sweep fires with the FIRST
    folder of the transcript, the home folder: that must not undo the name."""
    acme = _repo(place / "work" / "acme")
    with _Recorder() as rec:
        home = _home(place, rec.url)
        transcript = _grow(home, home, records=210)
        _fire(home, transcript, acme)
        assert (_pin(home), _offset(home)) == ("acme\tfiring", None), _log(home)
        for repo_in_home in (False, True):  # a home folder can be a repository itself
            if repo_in_home:
                subprocess.run(["git", "init", "-q", str(home)], check=True)
            _fire(home, transcript, home, ev="Backfill")
            assert _pin(home) == "acme\tfiring", _log(home)
        assert rec.requests == []
        _tokens(home, ACME=FAKE_PROJECT_TOKEN)
        _fire(home, transcript, home, ev="Backfill")
        assert {r["payload"]["project"] for r in rec.requests} == {"acme"}, _log(home)
        assert _offset(home) == str(transcript.stat().st_size)


@requires_git
@pytest.mark.parametrize("mode", ["local", "connector"])
def test_a_mode_that_can_send_without_an_offset_file_keeps_the_first_name(place: Path, mode: str):
    """No offset file does not mean "nothing was sent" there: LOCAL never writes one,
    and a CONNECTOR relay that did not answer in time may have delivered its text."""
    acme = _repo(place / "work" / "acme")
    calls = place / "calls"
    tool = place / "tool"
    # LOCAL hands the file to `uv run kb ingest-session`, CONNECTOR a chunk to `claude -p`.
    # Neither leaves an offset file here: the relay says that it failed.
    tool.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"{calls}"\ncat >/dev/null\necho FAILED\n'
    )
    tool.chmod(0o755)
    home = _home(place, "")
    (home / ".claude" / "kb-tokens.env").unlink()
    local = f"KB_DIR={place}\nUV={tool}\n"
    connector = f"KB_CONNECTOR=1\nCLAUDE_BIN={tool}\n"
    (home / ".claude" / "kb-flush.env").write_text(local if mode == "local" else connector)
    transcript = _grow(home, home)
    _fire(home, transcript, home)
    _grow(home, acme)
    _fire(home, transcript, acme)
    assert (_pin(home), _offset(home)) == ("owner\tfiring", None), _log(home)
    said = calls.read_text().splitlines()
    named = "--project owner " if mode == "local" else "project='owner'"
    assert len(said) == 2 and all(named in line for line in said), said


@requires_git
def test_the_sweep_books_its_firing_under_the_name_the_hook_found(place: Path):
    """The sweep reads the hook's refusal by the project's name. A firing that finds
    the repository logs the NEW name, and the sweep called that `no-progress`."""
    acme = _repo(place / "work" / "acme")
    home = _home(place, "http://127.0.0.1:9")
    transcript = _grow(home, home)
    _fire(home, transcript, home)
    _grow(home, acme)
    os.utime(transcript, (1700000000, 1700000000))
    (_state(home) / ".notoken-owner.stamp").write_text("0\n")  # the first refusal is hours old
    (_state(home) / ".checkpoints-trusted-since").write_text("2000-01-01T00:00:00Z\n")
    res = subprocess.run(
        ["bash", str(BACKFILL), "--push", "--hook", str(FLUSH), "--timeout", "20"],
        env={"HOME": str(home), "PATH": os.environ["PATH"], "KB_REPO": "/nonexistent"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert _pin(home) == "acme\tgitfirst", _log(home)
    assert f"backfill {SID[:8]} acme refused " in _log(home), _log(home)
    assert "no-progress" not in _log(home) + res.stdout


# ---------------------------------------------------------------------------
# The raw text in the temp folder
# ---------------------------------------------------------------------------

# Stands in for curl, claude and uv: notes who may read what lies in the temp folder, and
# makes a file of its own.
_LOOKER = r"""#!/usr/bin/env bash
cat >/dev/null
for f in "$TMPDIR"/*; do [ ! -f "$f" ] || ls -l "$f"; done >>"$SEEN"
: >"$SEEN.${0##*/}"
"""


def _look(tmp_path: Path, home: Path, cfg: str, answer: str, **env: str) -> tuple[set[str], Path]:
    """One firing whose sender looks at the temp folder. -> (the modes of the files it saw
    there, the path in front of the file each tool made: ``.curl``, ``.uv``)."""
    binp, temp, seen = tmp_path / "bin", tmp_path / "temp", tmp_path / "seen"
    binp.mkdir()
    temp.mkdir()
    for name in ("curl", "claude", "uv"):
        (binp / name).write_text(_LOOKER + answer)
        (binp / name).chmod(0o755)
    (home / ".claude" / "kb-flush.env").write_text(cfg.format(bin=binp))
    # A half-written last line: it is cut off, and the file that takes the chunk's place
    # is a new one, no longer the private one of mktemp.
    transcript = tmp_path / "work" / f"{SID}.jsonl"
    transcript.parent.mkdir()
    transcript.write_text(f'{{"timestamp":"{NEWER}","secret":"in the clear"}}\n{{"half')
    res = subprocess.run(
        ["bash", str(FLUSH)],
        input=json.dumps(_event(transcript, transcript.parent, "PreCompact")),
        env={
            "HOME": str(home),
            "PATH": f"{binp}:{os.environ['PATH']}",
            "TMPDIR": str(temp),
            "SEEN": str(seen),
            "KB_FLUSH_FOREGROUND": "1",
            "KB_SWEEP_INTERVAL": "0",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=90,
        umask=0o022,  # the usual one: whatever is made is readable for everybody
    )
    assert res.returncode == 0 and seen.exists(), (res.stderr, _log(home))
    return {line[:10] for line in seen.read_text().splitlines()}, seen


@pytest.mark.parametrize(
    ("cfg", "answer"),
    [
        ("KB_REST_URL=http://127.0.0.1:9\nKB_TOKEN=t\n", "printf 202\n"),
        (
            "KB_MCP_URL=http://127.0.0.1:9/mcp\nKB_TOKEN=t\n",
            r"printf 'HTTP/1.1 200 OK\r\nMcp-Session-Id: s\r\n\r\n'" + "\n",
        ),
        ("KB_CONNECTOR=1\nCLAUDE_BIN={bin}/claude\n", "echo 4001\n"),
    ],
    ids=["rest", "mcp", "connector"],
)
def test_nobody_else_can_read_the_text_while_it_is_sent(tmp_path: Path, cfg: str, answer: str):
    """The text is scrubbed on the server, so these files hold every secret the session
    saw. mktemp makes a private one, and the redirects after it made the rest 0644."""
    modes, _seen = _look(tmp_path, _hook_home(tmp_path), cfg, answer)
    assert modes == {"-rw-------"}, modes


def test_the_mint_leaves_the_repository_with_normal_file_modes(tmp_path: Path):
    """`uv run` writes into the owner's repository, which other users and containers read."""
    home = _hook_home(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    pin = _state(home) / f"{SID}.project"
    pin.write_text("acme\tgitfirst\n")  # a real repository's name: it may mint
    cfg = "KB_REST_URL=http://127.0.0.1:9\n"
    _modes, seen = _look(tmp_path, home, cfg, "echo minted\n", KB_REPO=str(repo))
    assert "auto-minted a project token" in _log(home), _log(home)
    assert oct(Path(f"{seen}.uv").stat().st_mode & 0o777) == "0o644"
    assert oct(Path(f"{seen}.curl").stat().st_mode & 0o777) == "0o600", "the upload was not private"


def test_the_mint_stores_its_token_beside_the_others(tmp_path: Path):
    """kb-tokens.env was copied with grep, which prints nothing of a file with one odd byte in
    it, and without the lock that install.sh takes. The machine has one name for all: KB_MACHINE.
    And the hook looks for the repository where docs/INSTALL.md puts it."""
    home, binp = _hook_home(tmp_path), tmp_path / "bin"
    repo = home / "kb" / "repo"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").touch()
    binp.mkdir()
    (binp / "uv").write_text(f'#!/usr/bin/env bash\necho "$*" >"{tmp_path}/said"\necho kbg_new\n')
    (binp / "uv").chmod(0o755)
    (home / ".claude" / "kb-flush.env").write_text(
        "KB_REST_URL=http://127.0.0.1:9\nKB_MACHINE=desk\n"
    )
    tokens = home / ".claude" / "kb-tokens.env"
    tokens.write_bytes(b"# mine \xff\x00\nKB_TOKEN_OTHER=x\nKB_TOKEN_ACME=\nKB_TOKEN_ACME_API=y\n")
    (_state(home) / f"{SID}.project").write_text("acme\tgitfirst\n")
    transcript = _grow(home, tmp_path)
    path = f"{binp}:{os.environ['PATH']}"
    _fire(home, transcript, tmp_path, KB_REPO="", PATH=path)
    assert (tmp_path / "said").read_text() == "run python - acme desk\n", _log(home)
    assert "auto-minted a project token (stored in" in _log(home) and "kbg_" not in _log(home)
    lines = tokens.read_bytes().splitlines()
    assert lines[1:] == [b"KB_TOKEN_OTHER=x", b"KB_TOKEN_ACME_API=y", b"KB_TOKEN_ACME=kbg_new"]
    assert oct(tokens.stat().st_mode & 0o777) == "0o600"
    assert sorted(p.name for p in tokens.parent.glob("kb-tokens*")) == ["kb-tokens.env"]


# ---------------------------------------------------------------------------
# The refusal that said only a number
# ---------------------------------------------------------------------------


class _Refusing(_Recorder):
    """A KB that takes nothing. ``answer`` is (status, body) for an upload; over MCP the
    first request of a call, the handshake, is answered with ``handshake``."""

    def __init__(self, answer: tuple[int, str], handshake: int = 200) -> None:
        super().__init__()
        recorder = self

        class Handler(self.server.RequestHandlerClass):
            def do_POST(self):  # noqa: N802
                raw = self._read()
                with recorder.lock:
                    recorder.requests.append({"path": self.path})
                rpc = json.loads(raw).get("method") if self.path == "/mcp" else None
                status, body = answer
                if rpc == "initialize":
                    status, body = handshake, "{}"
                elif rpc == "notifications/initialized":
                    status, body = 202, ""
                self.send_response(status)
                if rpc == "initialize" and handshake == 200:
                    self.send_header("Mcp-Session-Id", "s-1")
                self.send_header("Content-Length", str(len(body.encode())))
                self.end_headers()
                self.wfile.write(body.encode())

            def do_DELETE(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server.RequestHandlerClass = Handler


def _refused(
    tmp_path: Path, kb: _Refusing, *, mcp: bool = False, own: bool = True, **env: str
) -> list[str]:
    """One upload that ``kb`` refuses -> the lines it leaves in the log. The project has a
    token of its own, or only the machine's shared one."""
    home = _hook_home(tmp_path)
    where = f"KB_MCP_URL={kb.url}/mcp\n" if mcp else f"KB_REST_URL={kb.url}\n"
    shared = "" if own else f"KB_TOKEN={FAKE_PROJECT_TOKEN}\n"
    (home / ".claude" / "kb-flush.env").write_text(where + shared)
    if own:
        _tokens(home, ACME=FAKE_PROJECT_TOKEN)
    work = tmp_path / "acme"
    work.mkdir()
    transcript = _grow(home, work)
    os.utime(transcript, (1700000000, 1700000000))
    _fire(home, transcript, work, **env)
    assert kb.requests, "nothing was sent"
    assert _offset(home) == "0", "a refused upload moved the checkpoint"
    assert FAKE_PROJECT_TOKEN not in _log(home)
    return [line.split(" ", 1)[1] for line in _log(home).splitlines()]


PROXY_PAGE = "<!DOCTYPE html>\n<title>Attention Required!</title>\n<p>(blocked) sid=deadbeef</p>\n"


@requires_curl
@pytest.mark.parametrize(
    ("status", "body", "says"),
    [
        (
            400,
            '{"error": "project \'acme\' is not writable with this credential"}',
            "400: project 'acme' is not writable with this credential",
        ),
        (
            422,
            '{"detail": [{"type": "missing", "loc": ["body", "project"], "msg": "Required"}]}',
            '422: [ { "type": "missing", "loc": [ "body", "project" ], "msg": "Required" } ]',
        ),
        (
            403,
            PROXY_PAGE,
            "403: <!DOCTYPE html> <title>Attention Required!</title> <p> blocked sid deadbeef</p>",
        ),
        (413, "", "413"),
    ],
    ids=["the-kb", "a-bad-field", "a-proxy", "no-words"],
)
@pytest.mark.parametrize("backend", ["jq", "python"])
def test_a_refused_upload_logs_the_reason(
    tmp_path: Path, backend: str, status: int, body: str, says: str
):
    env = {}
    if backend == "python":
        (tmp_path / "bin").mkdir()
        _shadow_jq(tmp_path / "bin")
        env["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    with _Refusing((status, body)) as kb:
        lines = _refused(tmp_path, kb, **env)
    expected = [
        f"flush acme chunk FAILED ({says}) at offset 0 — will resume ev=PreCompact sid={SID[:8]}"
    ]
    if backend == "python":  # it prints a JSON list without jq's blanks around the items
        lines, expected = ([text.replace(" ", "") for text in side] for side in (lines, expected))
    assert lines == expected
    assert not (_state(tmp_path / "home") / f"{SID}.retry").exists(), "a refusal is not retried"


@requires_curl
@pytest.mark.parametrize("mcp", [False, True], ids=["rest", "mcp"])
def test_the_servers_words_cannot_forge_or_break_the_line(tmp_path: Path, mcp: bool):
    """The brief copies the line into the next session, keyed by its first `sid=`, and the
    sweep takes its detail up to the first `)`."""
    evil = "no) at offset 9\n2026 flush acme ok bytes=9 sid=deadbeef `rm`\x1b[31m é " + "z" * 300
    body = json.dumps({"error": {"message": evil} if mcp else evil})
    with _Refusing((400, body)) as kb:
        (line,) = _refused(tmp_path, kb, mcp=mcp)
        head, tail = (
            "flush acme chunk FAILED (",
            f") at offset 0 — will resume ev=PreCompact sid={SID[:8]}",
        )
        assert line.startswith(head) and line.endswith(tail), line
        reason = line.removeprefix(head).removesuffix(tail).split(": ", 1)[1]
        assert reason.isascii() and reason.isprintable() and len(reason) <= 120, reason
        assert not set("()=`") & set(reason) and "ok bytes 9 sid deadbeef rm [31m" in reason

        home = tmp_path / "home"
        res = subprocess.run(
            ["bash", str(BACKFILL), "--push", "--hook", str(FLUSH), "--timeout", "20"],
            env={"HOME": str(home), "PATH": os.environ["PATH"], "KB_FLUSH_FOREGROUND": "1"},
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert f"FAILED (failed: chunk FAILED ({'err' if mcp else '400'}: " in res.stdout, (
            res.stdout
        )
        assert reason[-20:] in res.stdout, "the sweep cut the reason off"
    # The session's own next success clears the warning: the line is keyed by ITS sid.
    log = home / ".claude" / "hooks" / "flush-session.log"
    failed = next(ln for ln in _log(home).splitlines() if " chunk FAILED " in ln)
    done = (
        f"2026-12-23T00:00:00+00:00 flush acme ok bytes=9 (offset 9/9) dup=0 ev=Stop sid={SID[:8]}"
    )
    (home / ".claude" / "kb-flush.env").write_text("# no transport: the log only\n")
    start = {"hook_event_name": "SessionStart", "source": "startup", "cwd": str(tmp_path / "acme")}
    for text, warned in ((failed, True), (f"{failed}\n{done}", False)):
        log.write_text(text + "\n")
        res = _run_hook(BRIEF, start, home)
        assert ("chunk FAILED" in res.stdout) is warned, res.stdout


@requires_curl
@pytest.mark.parametrize("mcp", [False, True], ids=["rest", "mcp"])
@pytest.mark.parametrize("own", [True, False], ids=["own-token", "shared-token"])
def test_a_refused_token_names_the_call_to_make(tmp_path: Path, mcp: bool, own: bool):
    """A 401 read `chunk FAILED (401) ... will resume`, which never came true; over MCP it
    read `(err)`. As NEEDS TOKEN it says what to do, and the sweep and the brief know it."""
    with _Refusing((401, '{"error": "unauthorized"}'), handshake=401) as kb:
        (line,) = _refused(tmp_path, kb, mcp=mcp, own=own)
        home = tmp_path / "home"
        tokens = home / ".claude" / "kb-tokens.env"
        why = "the KB refused KB_TOKEN_ACME (401: revoked, replaced or expired)"
        if not own:
            why = "the KB refused the shared KB_TOKEN (401) and there is no KB_TOKEN_ACME in "
            why += str(tokens)
        call = 'The KB tool kb_setup(project="acme") prints one block to run on this machine'
        if mcp:  # a new token is worth nothing at an address that takes none
            call += (
                ". This machine sends over MCP, and the public address of the KB takes no token "
                f"there: move {home / '.claude' / 'kb-flush.env'} away first, and the block sets "
                "the machine up for REST"
            )
        words = f"NEEDS TOKEN: {why}, so this session was NOT captured. {call}"
        assert line == f"flush acme {words} ev=PreCompact sid={SID[:8]}"
        assert "no shared KB_TOKEN" not in line and "FAILED" not in _log(home)

        # Said at every upload, not once an hour: the owner may have just added a bad token.
        def sweep(**env: str) -> str:
            res = subprocess.run(
                ["bash", str(BACKFILL), "--auto", "--hook", str(FLUSH), "--timeout", "20"],
                env={"HOME": str(home), "PATH": os.environ["PATH"], **env},
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert (res.returncode, res.stdout) == (0, ""), res.stdout + res.stderr
            return _log(home)

        log = sweep()
        assert log.count("flush acme NEEDS TOKEN: ") == 2 and "acme failed" not in log, log
        # The brief shows the newest line of a failure, and that is now the sweep's own: it
        # carries the call as well, without the sid= that would file it under the session.
        (own,) = [ln for ln in log.splitlines() if f" backfill {SID[:8]} acme refused " in ln]
        assert own.endswith(f" -- {words}"), own
        start = {"hook_event_name": "SessionStart", "source": "startup"}
        start["cwd"] = str(tmp_path / "acme")
        cfg = home / ".claude" / "kb-flush.env"
        transport = cfg.read_text()
        cfg.write_text("# no transport: the log only\n")
        res = _run_hook(BRIEF, start, home)
        assert "[KB sweep]" not in res.stdout and own in res.stdout, res.stdout

        cfg.write_text(transport)
        sweep(KB_SWEEP_STALL_RUNS="1")
    cfg.write_text("# no transport: the log only\n")
    res = _run_hook(BRIEF, start, home, {"KB_SWEEP_STALL_RUNS": "1"})
    (stalled,) = [ln for ln in res.stdout.splitlines() if ln.startswith("[KB sweep]")]
    remedy = 'refused -- kb_setup(project="acme") prints one block to run here'
    assert f"acme ({SID[:8]}) {remedy}" in stalled, stalled


TOOL_ERROR = json.dumps(
    {"result": {"isError": True, "content": [{"type": "text", "text": "queue full"}]}}
)


@requires_curl
@pytest.mark.parametrize(
    ("handshake", "answer", "says"),
    [
        (502, (200, ""), "no mcp session: HTTP 502"),
        (200, (524, PROXY_PAGE), "mcp error: HTTP 524 <!DOCTYPE html> <title>Attention"),
        (
            200,
            (404, '{"error": {"message": "Session not found"}}'),
            "mcp error: HTTP 404 Session not",
        ),
        (200, (200, TOOL_ERROR), "mcp tool rejected: queue full"),
    ],
    ids=["handshake", "proxy", "rpc-error", "tool-rejection"],
)
def test_an_mcp_failure_says_what_the_server_said(
    tmp_path: Path, handshake: int, answer: tuple[int, str], says: str
):
    with _Refusing(answer, handshake=handshake) as kb:
        lines = _refused(tmp_path, kb, mcp=True)
    assert len(lines) == 1 and lines[0].startswith(f"flush acme chunk FAILED (err: {says}"), lines
    assert lines[0].endswith(f" at offset 0 — will resume ev=PreCompact sid={SID[:8]}"), lines
    # The helper still cannot tell a passing failure from a final one: no retry marker.
    assert not (_state(tmp_path / "home") / f"{SID}.retry").exists()


@requires_curl
def test_a_kb_that_does_not_answer_over_mcp_reads_000(tmp_path: Path):
    kb = _Refusing((200, ""))
    kb.requests.append({"path": "nothing listens"})
    kb.server.server_close()
    (line,) = _refused(tmp_path, kb, mcp=True)
    assert line.startswith("flush acme chunk FAILED (err: no mcp session: HTTP 000) at offset 0")


@requires_curl
@pytest.mark.parametrize("backend", ["jq", "python"])
@pytest.mark.parametrize(
    ("status", "body", "says"),
    [
        (200, '{"result": {"content": [{"type": "text", "text": "queued 42"}]}}', "queued 42"),
        (401, '{"error": "unauthorized"}', "mcp error: HTTP 401 unauthorized"),
        (404, '{"error": {"code": -1, "message": "gone"}}', "mcp error: HTTP 404 gone"),
        (502, "", "mcp error: HTTP 502 unknown"),
        (524, "<html>\ntoo slow", "mcp error: HTTP 524 <html>\ntoo slow"),
        (200, '{"error": {"message": "bad call"}}', "mcp error: bad call"),
    ],
    ids=["ok", "string", "object", "empty", "page", "http-200"],
)
def test_the_mcp_helper_says_the_same_on_both_json_backends(
    tmp_path: Path, backend: str, status: int, body: str, says: str
):
    home = _hook_home(tmp_path)
    env = {"KB_TOKEN": FAKE_PROJECT_TOKEN}
    if backend == "python":
        binp = tmp_path / "bin"
        binp.mkdir()
        _shadow_jq(binp)
        env["PATH"] = f"{binp}:{os.environ['PATH']}"
    with _Refusing((status, body)) as kb:
        env["KB_MCP_URL"] = f"{kb.url}/mcp"
        res = _run_hook(MCPCALL, "", home, env, args=("kb_ingest_session", "{}"))
    good = says == "queued 42"
    assert res.returncode == (0 if good else 1), res.stderr
    assert (res.stdout if good else res.stderr) == says + "\n", (res.stdout, res.stderr)


@requires_curl
def test_each_line_in_the_log_says_when_on_a_mac_too(tmp_path: Path, monkeypatch):
    """`date -Is` is an error there. The time is one word, because the start of the next session
    counts the words of a line to find its project."""
    tools = tmp_path / "bin"
    tools.mkdir()
    refuses = 'case "$1" in -I*) exit 1 ;; esac'
    (tools / "date").write_text(f'#!/bin/sh\n{refuses}\nexec {shutil.which("date")} "$@"\n')
    (tools / "date").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    with _Refusing((400, "{}")) as kb:
        _refused(tmp_path, kb)
    lines = _log(tmp_path / "home").splitlines()
    when = r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4} flush acme "
    assert lines and all(re.match(when, line) for line in lines), lines
    for script in SHIPPED.glob("*.sh"):  # most lines are not written in this test
        assert not re.search(r"date -I\w*(?! 2>/dev/null \|\|)\b", script.read_text()), script.name


# ---------------------------------------------------------------------------
# The seed that was called cheap
# ---------------------------------------------------------------------------


def _seed(home: Path, value: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(BACKFILL), "--seed", SID, value],
        env={"HOME": str(home), "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_seed_says_first_how_far_it_moves_the_checkpoint(tmp_path: Path):
    """`--seed <sid> 0` after a restore of the KB sent whole sessions again. The step is
    printed before anything is written, so it is seen even when the seed is refused."""
    home = _hook_home(tmp_path)
    transcript = _grow(home, tmp_path, records=40)
    size = transcript.stat().st_size
    line = len(transcript.read_bytes().splitlines(keepends=True)[0])
    offset = _state(home) / f"{SID}.offset"
    seeded = f"seeded {SID[:8]} offset="

    res = _seed(home, str(line))  # no checkpoint yet: nothing to measure from
    assert res.stdout == f"{seeded}{line} (snapped from {line})\n", res.stdout + res.stderr
    ahead = _seed(home, "current").stdout.splitlines()
    assert ahead == [
        f"step: {size - line} bytes ahead, from {line} to {size} -- these bytes count as sent "
        "and are never sent",
        f"{seeded}{size} (snapped from {size})",
    ]
    assert _seed(home, "current").stdout == f"{seeded}{size} (snapped from {size})\n"

    back = (
        f"step: {size - line} bytes back, from {size} to {line} -- every part that went out in "
        "pieces after that byte is sent and stored again"
    )
    lock = _state(home) / f"{SID}.offset.lock"
    lock.touch()
    with lock.open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # a drain is running
        res = _seed(home, str(line + 1))
        assert res.returncode == 2 and res.stdout == back + "\n", res.stdout + res.stderr
        assert offset.read_text() == str(size)
    assert _seed(home, str(line + 1)).stdout.splitlines() == [
        back,
        f"{seeded}{line} (snapped from {line + 1})",
    ]
    assert offset.read_text() == str(line)

    offset.write_text("torn")  # nothing to measure from either
    assert _seed(home, "0").stdout == f"{seeded}0 (snapped from 0)\n"


CHEAP = "A low seed sends again every part that went out in pieces after that byte. "
CHEAP += "Take the number from `kb queue coverage`"


@pytest.mark.parametrize(
    ("path", "times"),
    [
        (REPO / "README.md", 0),
        (REPO / "SHARING.md", 1),
        (BACKFILL.parent / "SKILL.md", 0),
        (BACKFILL.parent / "REFERENCE.md", 1),
        (BACKFILL, 2),  # the header and --help
        (SHIPPED / BACKFILL.name, 2),
    ],
    ids=lambda v: str(v.relative_to(REPO)) if isinstance(v, Path) else "",
)
def test_no_text_calls_a_low_seed_cheap(path: Path, times: int):
    """Every drain ends inside a cell of the lattice, and a resend cuts that cell whole: to
    the KB it is new text. "Seed low, one overlapping chunk at most" stored a 10 MB session
    twice (rig case 34 pins the cut)."""
    text = " ".join(re.sub(r"(?m)^# ?", "", path.read_text()).split())
    assert text.count(CHEAP) == times, path
    for wrong in ("seed low", "low seed costs", "overlapping chunk", "a resend dedupes"):
        assert wrong not in text.lower(), (path, wrong)


# ---------------------------------------------------------------------------
# The checkpoint that could not be read
# ---------------------------------------------------------------------------


@requires_curl
@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
@pytest.mark.parametrize("mode", ["rest", "connector"])
def test_a_checkpoint_that_cannot_be_read_is_not_taken_for_0(tmp_path: Path, mode: str):
    """The checkpoints are private now. One `sudo claude` on a Mac leaves some that belong to
    root, and the next normal firing sent those sessions again from the first byte."""
    work = tmp_path / "work"
    work.mkdir()
    relay = tmp_path / "relay"
    with _Recorder() as rec:
        if mode == "connector":
            home, _rec = _connector_home(tmp_path)
        else:
            home = _hook_home(tmp_path)
            (home / ".claude" / "kb-flush.env").write_text(
                f"KB_REST_URL={rec.url}\nKB_TOKEN={FAKE_PROJECT_TOKEN}\n"
            )

        def sent() -> int:
            count = relay / ".n"
            return len(rec.requests) + (int(count.read_text()) if count.exists() else 0)

        transcript = _grow(home, work)
        _fire(home, transcript, work, RELAY_REC=str(relay))  # no file yet: that one counts from 0
        done = _offset(home)
        assert (sent(), done) == (1, str(transcript.stat().st_size)), _log(home)
        _grow(home, work)
        checkpoint = _state(home) / f"{SID}.offset"
        checkpoint.chmod(0)
        _fire(home, transcript, work, RELAY_REC=str(relay))
        assert sent() == 1 and f"(offset unreadable: {checkpoint})" in _log(home), _log(home)
        checkpoint.chmod(0o600)
        assert _offset(home) == done, "it was written over"
        _fire(home, transcript, work, RELAY_REC=str(relay))
        assert (sent(), _offset(home)) == (2, str(transcript.stat().st_size)), _log(home)
