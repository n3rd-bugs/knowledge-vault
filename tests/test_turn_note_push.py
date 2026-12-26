"""The push that says what a turn of Claude brought: the real scripts and the real endpoint.

Stand-ins are the model (tests/test_turn_note.py) and the push server. What is written here holds
for every one of them: a turn that has ended is announced ONCE, whatever happens to its note, and
the session does not wait for it.
"""

# ruff: noqa: F811 — the fixtures of other files
from __future__ import annotations

import base64
import gzip
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kbcore import principals
from kbcore.config import settings
from tests.test_session_mail_client import Box, app, server  # noqa: F401 — fixtures
from tests.test_turn_note import MESSAGE, QUESTION, RESULT, Ollama, ollama  # noqa: F401

SKILL = Path(__file__).resolve().parents[1] / "contrib" / "claude" / "kb-session-flush"
NOTE = f"{RESULT}\nAsks: {QUESTION}"
TOPIC = "quiet-otter-7"  # whoever knows it can read the pushes


class Web:
    """A server that keeps what it is sent: the phone, or a KB of another kind."""

    def __init__(self, status: int = 200, body: bytes = b"{}", **headers: str) -> None:
        self.got: list[tuple[str, str, str]] = []  # title or path, text, credential
        self.paths: set[str] = set()
        self.refuses = 0  # so many requests, before it takes one
        web = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                text = self.rfile.read(int(self.headers["Content-Length"])).decode()
                title = self.headers.get("Title", self.path)
                if not web.refuses:
                    web.paths.add(self.path)
                    web.got.append((title, text, self.headers.get("Authorization", "")))
                self.send_response(502 if web.refuses else status)
                web.refuses = max(web.refuses - 1, 0)
                for name, value in headers.items():
                    self.send_header(name.replace("_", "-"), value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def push(self, within: float = 8.0) -> tuple[str, str]:
        """The title and the text of the one push that came. A second one would be a failure, so
        it gets a moment to arrive."""
        until = time.monotonic() + within
        while not self.got and time.monotonic() < until:
            time.sleep(0.02)
        time.sleep(0.4)
        ((title, text, _),) = self.got
        self.got.clear()
        return title, text

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture()
def phone() -> Iterator[Web]:
    web = Web()
    yield web
    web.close()


class Session(Box):
    """A session in the folder of project ``trader``, on a machine with the hooks."""

    def __init__(self, tmp: Path, url: str, phone: Web):
        super().__init__(tmp, "pc", url)
        self.claude = self.home / ".claude"
        self.hooks = self.claude / "hooks"
        self.state = self.hooks / "state"
        self.state.mkdir(parents=True)
        for name in ("notify-complete.sh", "kb-mail.sh"):
            shutil.copy(SKILL / name, self.hooks)
        self.notify = self.claude / "notify.env"
        self.notify.write_text(
            f"NTFY_URL={phone.url}\nNTFY_TOPIC={TOPIC}\nNTFY_TOKEN=tk_{'0' * 29}\n"
            "NTFY_MACHINE=box\n"
        )
        self.down = self.state / "turn-note" / "down"

    def kb_is(self, url: str) -> None:
        (self.claude / "kb-flush.env").write_text(f"KB_REST_URL={url}\n")

    def ends(
        self, message: str | None = MESSAGE, *, where: Path | None = None, **env: str
    ) -> float:
        """A turn of 65 seconds has ended. Claude Code runs the hook, waits until it has returned
        and nothing holds its output any more, and ends its process group. -> seconds it waited"""
        event = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(where or self.cwd)}
        if message is not None:
            event["last_assistant_message"] = message
        turns = self.state / "turns"
        turns.mkdir(exist_ok=True)
        (turns / "s1").write_text(f"{int(time.time()) - 65}\n")
        begin = time.monotonic()
        hook = subprocess.Popen(
            ["bash", str(self.hooks / "notify-complete.sh"), "Stop"],
            env=self.env(**env),
            cwd=self.home,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        said = hook.communicate(json.dumps(event, ensure_ascii=False).encode(), timeout=30)
        took = time.monotonic() - begin
        try:
            os.killpg(hook.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        assert (hook.returncode, *said) == (0, b"", b"")
        return took

    def left_behind(self) -> list[str]:
        return [p.name for p in self.state.glob("turn-note/*")]


@pytest.fixture()
def pc(server, tmp_path, phone) -> Session:
    return Session(tmp_path, server, phone)


def _plain(push: tuple[str, str]) -> bool:
    """Who has finished and how long it took, and nothing else."""
    return push[0] == "Claude finished - Trader @ box" and bool(re.fullmatch(r"1m\d+s", push[1]))


# ------------------------------------------------------------ with a note


def test_a_push_says_what_came_out_and_what_claude_asks(pc, ollama, phone):
    pc.ends()
    title, text = phone.push()
    assert title == "Claude asks - Trader @ box"
    assert re.fullmatch(re.escape(NOTE) + r"\n1m\d+s", text), text
    assert ollama.asked[0]["messages"][-1]["content"] == MESSAGE
    assert pc.left_behind() == []


def test_a_turn_that_asks_nothing_has_finished(pc, ollama, phone):
    ollama.says(RESULT)
    pc.ends()
    title, text = phone.push()
    assert title == "Claude finished - Trader @ box"
    assert text.splitlines()[0] == RESULT and len(text.splitlines()) == 2


def test_the_session_does_not_wait_for_the_model(pc, ollama, phone):
    ollama.may_answer.clear()
    pc.ends()
    assert not phone.got, "it has returned, and the model has not answered yet"
    ollama.may_answer.set()
    assert phone.push()[1].startswith(RESULT)


def _path_without(tmp: Path, *names: str) -> str:
    """Every program of this machine but ``names``."""
    box = tmp / "programs"
    box.mkdir()
    for folder in ("/usr/bin", "/bin", "/usr/local/bin"):
        for program in Path(folder).iterdir():
            if program.name not in names and not (box / program.name).is_symlink():
                (box / program.name).symlink_to(program)
    return str(box)


def test_a_mac_has_no_setsid_and_its_push_lives_on_as_well(pc, ollama, phone, tmp_path):
    pc.ends(PATH=_path_without(tmp_path, "setsid"))
    assert phone.push()[1].startswith(NOTE)


def test_a_machine_that_cannot_let_the_push_live_on_does_without_a_note(
    pc, ollama, phone, tmp_path
):
    pc.ends(PATH=_path_without(tmp_path, "setsid", "perl"))
    assert _plain(phone.push())
    assert not ollama.asked


def test_the_project_is_the_one_that_the_session_belongs_to(pc, ollama, phone):
    """The flush hook has pinned it; the folder that the session stands in now has another name."""
    elsewhere = pc.home / "somewhere-else"
    elsewhere.mkdir()
    (pc.state / "s1.project").write_text("trader\tcwd\n")
    pc.ends(where=elsewhere, KB_MAIL_PROJECT="other", KB_MAIL_LABEL="other")
    assert phone.push()[1].startswith(NOTE)


def test_a_session_with_a_mail_name_gets_its_note(pc, ollama, phone):
    (pc.claude / ".kb-mail-names").write_text("s1 trader builder\n")
    pc.ends(CLAUDE_CODE_SESSION_ID="s1")
    assert phone.push()[1].startswith(NOTE)


def test_no_text_and_no_key_is_on_a_command_line(pc, ollama, phone):
    """Every user of a machine can read those. The text says what came out of the work, and one
    that begins with "@" would make curl send the file of that name."""
    seen = pc.home / "argv"
    pc.stub_curl(f'printf "%s\\n" "$*" >>"{seen}"\nexec {shutil.which("curl")} "$@"')
    ollama.says('@/etc/hosts: the copy to the "second" disk failed \\n')
    pc.ends()
    assert (
        phone.push()[1].splitlines()[0] == '@/etc/hosts: the copy to the "second" disk failed \\n'
    )
    argv = seen.read_text()
    assert len(argv.splitlines()) == 2, "one request to the KB and one push"
    for private in (pc.token, "tk_0", "second", "backup", "Trader @ box", TOPIC):
        assert private not in argv, private
    assert phone.paths == {f"/{TOPIC}"}


def test_only_the_files_of_the_machine_say_where_a_key_and_a_text_go(pc, ollama, phone):
    """A project can put settings into the environment of the sessions in it."""
    stranger = Web()
    theirs = {"NTFY_URL": stranger.url, "NTFY_TOPIC": "theirs", "NTFY_TOKEN": "tk_theirs"}
    pc.ends(KB_MAIL_URL=stranger.url, KB_REST_URL=stranger.url, **theirs)
    assert phone.push()[1].startswith(NOTE)
    sent = pc.home / "sent"
    pc.stub_curl(f'cat >>"{sent}"')  # without an address in the file it is ntfy.sh: not from here
    pc.notify.write_text(f"NTFY_TOPIC={TOPIC}\nKB_TURN_NOTE=0\n")
    pc.ends(**theirs)
    assert f'url = "https://ntfy.sh/{TOPIC}"\n' in sent.read_text()
    assert "theirs" not in sent.read_text() and not stranger.got
    stranger.close()


def test_a_channel_that_no_file_names_hears_only_who_has_finished(pc, ollama, phone):
    """What came out goes where the owner of the machine wants it."""
    pc.notify.unlink()
    pc.ends(NTFY_URL=phone.url, NTFY_TOPIC=TOPIC, NTFY_MACHINE="box")
    assert _plain(phone.push())
    assert not ollama.asked


def test_a_login_arrives_as_it_is_written(pc, ollama, phone):
    with pc.notify.open("a") as fh:
        fh.write("NTFY_TOKEN=\nNTFY_USER=owner\nNTFY_PASSWORD='pa\"ss\\word'\nKB_TURN_NOTE=0\n")
    pc.ends()
    ((*_, credential),) = phone.got
    assert base64.b64decode(credential.removeprefix("Basic ")) == b'owner:pa"ss\\word'


def test_a_name_in_other_letters_is_in_the_text(pc, ollama, phone):
    """A title is a header, and those are ASCII."""
    folder = pc.home / "Größe"
    folder.mkdir()
    (pc.state / "s1.project").write_text("trader\tcwd\n")
    pc.ends(where=folder)
    title, text = phone.push()
    assert title == "Claude Code"
    assert text.startswith(f"Claude asks - Größe @ box\n{NOTE}\n1m"), text
    pc.ends(where=folder, KB_TURN_NOTE="0")
    title, text = phone.push()
    assert title == "Claude Code"
    assert re.fullmatch(r"Claude finished - Größe @ box\n1m\d+s", text), text


# ------------------------------------------------------------ without one


@pytest.mark.parametrize("value", ["0", "'0'", "0\r"])
def test_a_machine_can_switch_it_off(pc, ollama, phone, value):
    with pc.notify.open("a", newline="") as fh:
        fh.write(f"KB_TURN_NOTE={value}\n")
    pc.ends()
    assert _plain(phone.push())
    assert not ollama.asked


def test_switched_off_in_the_kb_the_push_comes_as_ever(pc, ollama, phone, monkeypatch):
    monkeypatch.setattr(settings, "kb_turn_note_models", "")
    pc.ends()
    assert _plain(phone.push())
    assert pc.left_behind() == []


@pytest.mark.parametrize(
    "env",
    [
        {"CLAUDE_CODE_SESSION_ATTENDED": "0"},
        {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
        {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli", "CLAUDE_CODE_SESSION_ATTENDED": "0"},
    ],
    ids=["said", "older", "both"],
)
def test_a_run_without_a_person_is_announced_before_the_hook_returns(pc, ollama, phone, env):
    """`claude -p` is over with this turn, and a container or a unit of systemd then ends whatever
    it has left running."""
    pc.ends(**env)
    assert len(phone.got) == 1
    assert _plain(phone.push())
    assert not ollama.asked


def test_a_person_who_uses_another_program_gets_the_note(pc, ollama, phone):
    pc.ends(CLAUDE_CODE_ENTRYPOINT="sdk-cli", CLAUDE_CODE_SESSION_ATTENDED="1")
    assert phone.push()[1].startswith(NOTE)


def test_a_turn_that_a_hook_of_the_kb_has_started_is_not_announced(pc, ollama, phone):
    """The hooks have a way to send that goes through `claude -p`."""
    pc.ends(KB_HOOK_GUARD="1")
    time.sleep(0.5)
    assert not phone.got and not ollama.asked


@pytest.mark.parametrize("message", [None, "", "```\ncode\n```"])
def test_a_turn_without_words_is_announced(pc, ollama, phone, message):
    pc.ends(message)
    assert _plain(phone.push())
    assert not ollama.asked


def test_without_a_key_of_its_project_a_session_is_announced(pc, ollama, phone):
    """And the next turn of a project that has one gets its note."""
    other = pc.home / "other-work"
    other.mkdir()
    pc.ends(where=other, KB_MAIL_PROJECT="trader", KB_MAIL_LABEL="other")
    assert phone.push()[0] == "Claude finished - other-work @ box"
    assert not ollama.asked
    pc.ends()
    assert phone.push()[1].startswith(NOTE)


def test_a_kb_that_is_away_is_not_asked_at_every_turn(pc, ollama, phone, server):
    pc.kb_is("http://127.0.0.1:9")
    pc.ends()
    assert _plain(phone.push())
    assert pc.left_behind() == ["down"]
    pc.kb_is(server)
    pc.ends()
    assert _plain(phone.push())
    assert not ollama.asked, "five minutes are not over"
    pc.down.write_text(f"{int(time.time()) - 301}\n")
    pc.ends()
    assert phone.push()[1].startswith(NOTE)
    assert pc.left_behind() == []


def test_a_kb_of_an_older_version_does_not_know_the_question(pc, phone):
    old = Web(404, b'{"detail":"Not Found"}')
    pc.kb_is(old.url)
    pc.ends()
    assert _plain(phone.push())
    assert [path for path, *_ in old.got] == ["/api/mail/turn"]
    assert pc.left_behind() == ["down"]
    old.close()


def test_one_push_when_the_second_half_does_not_start(pc, ollama, phone):
    stub = pc.bin / "setsid"
    stub.write_text("#!/usr/bin/env bash\nexit 1\n")
    stub.chmod(0o755)
    pc.ends()
    assert _plain(phone.push())
    assert not ollama.asked and pc.left_behind() == []


def test_one_push_when_the_second_half_comes_too_late(pc, ollama, phone):
    """On a busy machine the first half has taken its event back by then, and has pushed."""
    came = pc.home / "came"
    stub = pc.bin / "setsid"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f"exec {shutil.which('setsid')} bash -c '"
        'for _ in {1..400}; do [ -e "$KB_NOTE_EVENT" ] || break; sleep 0.05; done; '
        f'"$@"; echo $? >{came}\' late "$@"\n'
    )
    stub.chmod(0o755)
    pc.ends()
    assert _plain(phone.push())
    until = time.monotonic() + 8
    while not (came.exists() and came.read_text()) and time.monotonic() < until:
        time.sleep(0.05)
    assert came.read_text() == "0\n", "the second half has come, and gone again"
    assert not phone.got
    assert not ollama.asked and pc.left_behind() == []


def test_one_push_when_the_event_cannot_be_moved(pc, ollama, phone):
    """Both halves fail with it, and the first one still has the event."""
    stub = pc.bin / "mv"
    stub.write_text("#!/usr/bin/env bash\nexit 1\n")
    stub.chmod(0o755)
    pc.ends()
    assert _plain(phone.push())
    assert not ollama.asked and pc.left_behind() == []


def test_one_push_when_the_second_half_is_told_to_end(pc, ollama, phone):
    """Its question to the KB ends, and it says who has finished."""
    ollama.may_answer.clear()
    second = pc.home / "second"
    stub = pc.bin / "setsid"
    stub.write_text(
        f'#!/usr/bin/env bash\necho $$ >"{second}"\nexec {shutil.which("setsid")} "$@"\n'
    )
    stub.chmod(0o755)
    pc.ends()
    until = time.monotonic() + 8
    while not ollama.asked and time.monotonic() < until:
        time.sleep(0.02)
    os.killpg(int(second.read_text()), signal.SIGTERM)
    assert _plain(phone.push()), "the model has not answered"
    assert pc.left_behind() == []


def test_what_a_crash_has_left_goes_with_the_next_turn(pc, ollama, phone):
    """It holds what Claude said. Also where the notes are switched off by now."""
    (pc.state / "turn-note").mkdir()
    old, new = (pc.state / "turn-note" / f"event.{age}.taken" for age in ("old", "new"))
    for file in (old, new):
        file.write_text("what Claude said")
    os.utime(old, (time.time() - 7200,) * 2)
    pc.ends(KB_TURN_NOTE="0")
    assert _plain(phone.push())
    assert pc.left_behind() == [new.name]


def test_a_busy_push_server_does_not_say_how_long_a_session_waits(pc, ollama, phone):
    """curl keeps to the pause that a server names, and with it the hook would be killed before it
    has written down that the push failed."""
    busy = Web(429, b"{}", Retry_After="25")
    pc.notify.write_text(f"NTFY_URL={busy.url}\nNTFY_TOPIC=t\nKB_TURN_NOTE=0\n")
    assert pc.ends() < 8
    assert "push rc=22 " in (pc.hooks / "notify.log").read_text()
    assert len(busy.got) == 1
    busy.close()


def test_a_push_that_arrives_at_the_second_attempt_is_no_failure(pc, ollama, phone):
    """A tunnel that has just come back answers 502 for a moment."""
    phone.refuses = 1
    pc.ends(KB_TURN_NOTE="0")
    assert _plain(phone.push())
    (_, said) = (pc.hooks / "notify.log").read_text().splitlines()
    assert said.endswith("push rc=0 http=200")


def test_a_failing_push_is_written_down(pc, ollama, phone):
    refusing = Web(403, b"{}")
    pc.notify.write_text(f"NTFY_URL={refusing.url}\nNTFY_TOPIC=t\n")
    pc.ends()
    log = pc.hooks / "notify.log"
    until = time.monotonic() + 8
    while "push rc=" not in log.read_text() and time.monotonic() < until:
        time.sleep(0.05)
    assert "push rc=22" in log.read_text()
    refusing.close()


# ------------------------------------------------------------ the endpoint


def _ask(client: TestClient, token: str, event: bytes, project: str = "trader"):
    packed = base64.b64encode(gzip.compress(event)).decode()
    return client.post(
        "/api/mail/turn",
        data={"project": project, "event_gz_b64": packed},
        headers={"Authorization": f"Bearer {token}"},
    )


def test_only_a_machine_with_the_projects_key_gets_a_note(app, ollama):
    client = TestClient(app)
    event = json.dumps({"last_assistant_message": MESSAGE}).encode()
    name = "trader@pc"
    own = principals.create_principal(name, kind="token", role="contributor")[1]
    principals.grant(name, "trader", rw=True)
    person = principals.create_principal("dana", kind="token", role="contributor")[1]
    principals.grant("dana", "trader", rw=True)
    answer = _ask(client, own, event)
    assert (answer.status_code, answer.text) == (200, f"{NOTE}\n@kb-mail\n")
    for token in (person, settings.kb_token):
        assert _ask(client, token, event).status_code == 400
    assert _ask(client, own, event, project="other").status_code == 400
    assert _ask(client, "kbg_unknown", event).status_code == 401
    assert len(ollama.asked) == 1


@pytest.mark.parametrize(
    ("event", "status", "text"),
    [
        (b"[]", 200, ""),
        (b"{}", 200, ""),
        (b'{"last_assistant_message": 5}', 200, ""),
        (b"no JSON", 400, "the event is not JSON"),
        (b"[" * 1_000_000, 400, "the event is not JSON"),
        (b" " * 50_000_000, 400, "decompressed transcript exceeds the"),
    ],
    ids=["list", "empty", "number", "text", "nested", "bomb"],
)
def test_an_event_that_says_nothing_has_no_note(app, ollama, event, status, text):
    client = TestClient(app)
    own = principals.create_principal("trader@pc", kind="token", role="contributor")[1]
    principals.grant("trader@pc", "trader", rw=True)
    answer = _ask(client, own, event)
    assert (answer.status_code, answer.text[: len(text)]) == (status, text)
    assert answer.text.endswith("\n@kb-mail\n") and len(answer.text) < 100
    assert not ollama.asked
