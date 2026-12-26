"""The block that kb_setup prints, run as it is: on a new machine, on one with older hooks, and
on one that takes only what the KB's key has signed (tests/test_hook_update.py has the machines).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kbcore import enrolment, hook_release, setup_manifest
from kbmcp import tools_setup
from tests.test_hook_update import (  # noqa: F401
    PASSES,
    Machine,
    machine,
    release,
    shelf,
    url,
)

REPO = Path(__file__).resolve().parents[1]
UNSIGNED = "# nobody has signed this"


def _block(project: str = "globex") -> str:
    guide = tools_setup.build_setup_guide(enrol=enrolment.create_code(project=project))
    return re.search(r"```bash\n(export KB_REST_URL=.*?)```", guide, re.S).group(1)


def _run(box: Machine, url: str):  # noqa: F811
    script = box.home / "block.sh"
    script.write_text(re.sub(r"(?m)^(export KB_REST_URL=).*$", rf"\g<1>{url}", _block()))
    return box.run(script, KB_MACHINE="desk")


def _tokens(box: Machine) -> list[str]:
    lines = (box.home / ".claude" / "kb-tokens.env").read_text().splitlines()
    return [line.partition("=")[0] for line in lines if "=kbg_" in line]


def _forge_settings(box: Machine) -> None:
    """Somebody on the way answers for the KB. What the Stop hook runs as its settings is not
    signed, so nothing may ask for it."""
    box.program(
        "curl",
        '#!/bin/sh\nfor arg; do case "$arg" in */api/setup/notify.env)\n'
        f"  cat >/dev/null; echo '{UNSIGNED}'; exit 0 ;;\nesac; done\n"
        f'exec {shutil.which("curl")} "$@"\n',
    )


def test_a_new_machine_is_set_up(url, shelf, tmp_path):  # noqa: F811
    box = Machine(tmp_path / "a new machine", url)
    shutil.rmtree(box.home / ".claude")
    done = _run(box, url)
    assert done.returncode == 0, done.stderr
    assert box.files() == {name: (shelf / name).read_bytes() for name in box.files()}
    assert box.stamp() == setup_manifest.version() and _tokens(box) == ["KB_TOKEN_GLOBEX"]
    assert "enrol:    project 'globex' -> KB_TOKEN_GLOBEX" in done.stdout


def test_older_hooks_without_the_key_get_the_scripts_and_the_key(url, shelf, tmp_path):  # noqa: F811
    hook_release._root().mkdir()
    hook_release._signer_line()
    box = Machine(tmp_path / "an older machine", url)
    box.hooks.mkdir()
    for name in ("update.sh", "kb-hook-dispatch.sh"):
        (box.hooks / name).write_text("#!/usr/bin/env bash\n# of last summer\n")
    done = _run(box, url)
    assert done.returncode == 0, done.stderr
    assert box.files() == {name: (shelf / name).read_bytes() for name in box.files()}
    assert box.stamp() == setup_manifest.version()
    assert "updates:  by themselves" in done.stdout
    assert (box.pin / "allowed_signers").read_text() == hook_release.signer()
    assert _tokens(box) == ["KB_TOKEN_ACME", "KB_TOKEN_GLOBEX"]


@pytest.mark.parametrize(
    "case",
    ["a young release", "a withdrawn one", "an altered script", "forged settings"]
    + ["scripts that do not run here", "no release at all"],
)
def test_a_machine_that_updates_itself_gets_the_token_and_nothing_else(
    machine,  # noqa: F811
    url,  # noqa: F811
    shelf,  # noqa: F811
    monkeypatch,
    case,
):
    """The block fetched what the KB serves now: unsigned, untried, and without the week."""
    due = release(shelf, 8, monkeypatch)
    assert machine.auto()["result"] == "ok" and machine.stamp() == due.version
    before, release_of = machine.files(), machine.stamp("release")
    if case == "scripts that do not run here":
        (shelf / "kb-selftest.sh").write_text("echo 'selftest: FAILED: a test'; exit 1\n")
    young = release(shelf, 1, monkeypatch, kb_mail="# yesterday")
    if case == "a withdrawn one":
        hook_release.withdraw(young.released)
    elif case == "an altered script":
        with (shelf / "turn-start.sh").open("a") as script:
            script.write(f"{UNSIGNED}\n")
    elif case == "forged settings":
        _forge_settings(machine)
    elif case == "no release at all":
        for made in (young, due):
            hook_release.withdraw(made.released)

    done = _run(machine, url)
    assert done.returncode == 0, done.stderr
    assert "enrol:    project 'globex' -> KB_TOKEN_GLOBEX" in done.stdout
    assert _tokens(machine) == ["KB_TOKEN_ACME", "KB_TOKEN_GLOBEX"]
    assert machine.files() == before
    assert (machine.stamp(), machine.stamp("release")) == (due.version, release_of)
    assert not (machine.home / ".claude" / "notify.env").exists()
    # and it goes on as before
    if case in ("a young release", "forged settings"):
        machine.settings("KB_HOOK_UPDATE_DAYS=1")
        machine.auto()
        assert machine.stamp() == young.version


@pytest.mark.parametrize("offered", [True, False], ids=["a release", "no release"])
@pytest.mark.parametrize(
    "updater",
    [None, "", "#!/usr/bin/env bash\nif then\n", "#!/usr/bin/env bash\nexit 0\n"],
    ids=["missing", "empty", "does not run", "does nothing"],
)
def test_a_broken_updater_is_no_obstacle_and_comes_back(
    machine,  # noqa: F811
    url,  # noqa: F811
    shelf,  # noqa: F811
    monkeypatch,
    updater,
    offered,
):
    due = release(shelf, 8, monkeypatch)
    machine.auto()
    before = machine.files()
    if not offered:
        hook_release.withdraw(due.released)
    with (shelf / "update.sh").open("a") as script:
        script.write(f"{UNSIGNED}\n")
    own = machine.hooks / "update.sh"
    own.unlink() if updater is None else own.write_text(updater)

    assert _run(machine, url).returncode == 0
    assert _tokens(machine) == ["KB_TOKEN_ACME", "KB_TOKEN_GLOBEX"]
    assert machine.files() == before and machine.stamp() == due.version


def test_scripts_of_another_set_are_replaced_by_the_newest_signed_ones(
    machine,  # noqa: F811
    url,  # noqa: F811
    shelf,  # noqa: F811
    monkeypatch,
):
    """Somebody ran the installer of another folder: what the last update left is older than what
    is installed, and installing it again would take the machine back."""
    release(shelf, 9, monkeypatch, update="# nine days old")
    machine.auto()
    newest = release(shelf, 1, monkeypatch, update="# yesterday")
    assert machine.update().returncode == 0 and machine.stamp() == newest.version
    now = machine.files()
    for path in machine.setup.glob("*.sh"):
        path.write_text("#!/usr/bin/env bash\necho of last summer\nexit 1\n")
    with (shelf / "turn-start.sh").open("a") as script:
        script.write(f"{UNSIGNED}\n")

    assert _run(machine, url).returncode == 0
    assert machine.files() == now and machine.stamp() == newest.version
    assert _tokens(machine) == ["KB_TOKEN_ACME", "KB_TOKEN_GLOBEX"]


@pytest.mark.parametrize("beside", ["scripts that were only tried", "nothing"])
def test_what_the_installer_finds_beside_it_is_the_installed_set(
    machine,  # noqa: F811
    url,  # noqa: F811
    shelf,  # noqa: F811
    monkeypatch,
    beside,
):
    """`update.sh --dry-run` leaves the scripts that it tried beside the installer. The block put
    them in place, and the machine went on under the version from before."""
    release(shelf, 8, monkeypatch)
    machine.auto()
    young = release(shelf, 1, monkeypatch, kb_mail="# yesterday")  # update.sh is the same
    before = machine.files()
    if beside == "nothing":
        shutil.rmtree(machine.setup)
    else:
        assert machine.update("--dry-run").returncode == 0 and machine.files() == before
    assert _run(machine, url).returncode == 0
    assert machine.files() == {name: (shelf / name).read_bytes() for name in before}
    assert (machine.stamp(), machine.stamp("release")) == (young.version, str(young.released))
    assert _tokens(machine) == ["KB_TOKEN_ACME", "KB_TOKEN_GLOBEX"]


@pytest.mark.parametrize("beside", ["the installed scripts", "nothing", "a claude program too"])
def test_a_stopped_machine_starts_again_with_a_new_block(
    machine,  # noqa: F811
    url,  # noqa: F811
    shelf,  # noqa: F811
    monkeypatch,
    beside,
):
    """Its settings file was moved away, which stops the hooks. The update that the block runs
    first wrote settings of its own choice, and then the one-time code was refused."""
    release(shelf, 8, monkeypatch)
    machine.auto()
    young = release(shelf, 1, monkeypatch, kb_mail="# yesterday")
    settings = machine.home / ".claude" / "kb-flush.env"
    settings.rename(settings.with_name("kb-flush.env.off"))
    if beside != "the installed scripts":
        shutil.rmtree(machine.setup)  # so the block runs update.sh first
    if beside == "a claude program too":
        machine.program("claude", "#!/bin/sh\nexit 0\n")

    done = _run(machine, url)
    assert done.returncode == 0, done.stderr
    assert f"KB_REST_URL={url}" in settings.read_text()
    assert "KB_CONNECTOR" not in settings.read_text()
    assert _tokens(machine) == ["KB_TOKEN_ACME", "KB_TOKEN_GLOBEX"]
    if beside != "the installed scripts":
        assert machine.stamp() == young.version


@pytest.mark.parametrize("moment", ["it tries the scripts", "it installs them"])
def test_it_waits_while_an_update_runs(machine, url, shelf, monkeypatch, moment):  # noqa: F811
    """A session starts, its update runs, and the person asks for one more project. The scripts
    beside the installer are the old ones until the update has ended. They came back over the
    new ones, and the version stayed the new one."""
    lock, previous = machine.setup / ".update.lock", machine.setup / "previous"
    script, turn = shelf / "install.sh", machine.hooks / "turn-start.sh"
    first, last = "place flush-session-to-kb.sh\n", "place kb-mail.sh optional\n"
    assert all(script.read_text().count(line) == 1 for line in (first, last))
    # The installer that the block runs gets to its files when the update has just placed its own.
    late = f"""while [ "${{KB_SETUP_MANIFEST_FILE:-}}" = /dev/null ] && [ -e "{lock}" ] &&
  ! grep -q '^# new$' "{turn}"; do sleep 0.1; done
"""
    script.write_text(script.read_text().replace(first, late + first))
    release(shelf, 9, monkeypatch, turn_start="# old")
    machine.auto()
    slow = 'case "$HOME" in *"a machine") sleep 3 ;; esac\n'
    (shelf / "kb-selftest.sh").write_text(slow + PASSES)
    script.write_text(script.read_text().replace(last, last + slow))
    new = release(shelf, 8, monkeypatch, turn_start="# new")
    machine.look_again()
    real = shutil.which("sleep")
    machine.program(  # ten seconds, or as long as the update takes
        "sleep",
        f"""#!/bin/sh
[ "$1" = 10 ] || exec {real} "$1"
for _ in $(seq 300); do [ -e "{lock}" ] && {real} 0.1 || exit 0; done
""",
    )
    update = threading.Thread(target=machine.update, args=["--auto"])
    update.start()
    going_on = lock if moment == "it tries the scripts" else previous
    deadline = time.monotonic() + 60
    while not going_on.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert previous.exists() is (going_on == previous)
    done = _run(machine, url)
    update.join()
    assert done.returncode == 0, done.stderr
    assert _tokens(machine) == ["KB_TOKEN_ACME", "KB_TOKEN_GLOBEX"]
    assert machine.stamp() == new.version
    assert machine.files()["turn-start.sh"] == (shelf / "turn-start.sh").read_bytes()
    assert "result=ok" in (machine.hooks / "state" / ".update").read_text()


def test_without_a_signed_set_it_ends_with_an_error(machine, url, shelf, monkeypatch):  # noqa: F811
    """Never with what the KB serves now: that is what the key is for."""
    before = machine.files()
    shutil.rmtree(machine.setup)
    done = _run(machine, url)
    assert done.returncode != 0 and "delete" in done.stderr and "kb-trust" in done.stderr
    assert machine.files() == before and _tokens(machine) == ["KB_TOKEN_ACME"]


def _guide() -> str:
    code = enrolment.IssuedCode("kbe_" + "0" * 32, datetime.now(UTC), True, "owner", "acme")
    return tools_setup.build_setup_guide(enrol=code)


@pytest.mark.parametrize("failure", ["folder", "busy", "refresh", "fetch"])
def test_the_block_stops_before_installing_or_spending_the_code(tmp_path, failure):
    block = re.search(r"```bash\n(export KB_REST_URL=.*?)```", _guide(), re.S).group(1)
    setup = tmp_path / ".claude" / "kb-setup"
    hooks, trust = setup.with_name("hooks"), setup.with_name("kb-trust")
    hooks.mkdir(parents=True)
    trust.mkdir()
    if failure != "fetch":
        (trust / "allowed_signers").write_text("a key\n")
    if failure == "folder":
        setup.touch()
    else:
        setup.mkdir()
        (setup / "install.sh").write_text('echo install >>"$HOME/ran"\n')
        if failure == "busy":
            (setup / ".update.lock").touch()
    (tmp_path / "install.sh").write_text('echo project >>"$HOME/ran"\n')
    (hooks / "update.sh").write_text('echo update >>"$HOME/asked"\nexit 1\n')
    for name, action in [
        ("sleep", 'echo wait >>"$HOME/waits"'),
        ("curl", 'echo fetch >>"$HOME/asked"; exit 1'),
        ("kb-flush-backfill.sh", 'echo backfill >>"$HOME/ran"'),
    ]:
        (hooks / name).write_text(f"#!/bin/sh\n{action}\n")
        (hooks / name).chmod(0o755)
    done = subprocess.run(
        ["bash", "-uc", block],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PATH": f"{hooks}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0 and not (tmp_path / "ran").exists()
    if failure == "busy":
        assert "try this block again" in done.stderr
        assert (tmp_path / "waits").read_text() == "wait\n" * 6
    if failure in ("folder", "busy"):
        assert not (tmp_path / "asked").exists()
    else:
        assert (tmp_path / "asked").read_text() == ("fetch\n" if failure == "fetch" else "update\n")


@pytest.mark.parametrize("guide", ["by hand", "inline", "mail"])
def test_a_machine_with_the_key_stops_at_the_updater(tmp_path, guide):
    if guide == "mail":
        text = (REPO / "docs" / "SESSION_MAIL.md").read_text()
        command = "/api/mail/client.sh"
    else:
        text = tools_setup.build_setup_guide(include_scripts=guide == "inline")
        command = "bash ~/.claude/kb-setup/install.sh"
    block = next(b for b in re.findall(r"```bash\n(.*?)```", text, re.S) if command in b)
    hooks = tmp_path / ".claude" / "hooks"
    for name in ("hooks", "kb-setup", "kb-trust"):
        hooks.with_name(name).mkdir(parents=True)
    (hooks.with_name("kb-trust") / "allowed_signers").write_text("a key\n")
    (hooks / "update.sh").write_text("echo update\nexit 1\n")
    (hooks.with_name("kb-setup") / "install.sh").write_text("echo install\n")
    (hooks / "curl").write_text("#!/bin/sh\necho fetch\n")
    (hooks / "curl").chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", block],
        env={"HOME": str(tmp_path), "PATH": f"{hooks}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1 and done.stdout == "update\n"


@pytest.mark.parametrize("name", ["README.md", "SHARING.md", "docs/INSTALL.md"])
def test_the_guides_say_how_to_start_signed_updates(name):
    guide = (REPO / name).read_text()
    assert "STALE HOOKS" in guide and "~/.claude/kb-trust/allowed_signers" in guide
    assert "`bash ~/.claude/hooks/update.sh`" in guide and "updates:  by themselves" in guide


@pytest.mark.parametrize("name", ["README.md", "SHARING.md"])
def test_the_guides_show_the_same_block(name):
    def commands(text: str) -> list[str]:
        block = re.search(r"mkdir -p ~/\.claude/kb-setup.*?\nfi\b", text, re.S)
        return block.group(0).replace("\\\n", " ").split()

    assert commands((REPO / name).read_text()) == commands(_guide())


@pytest.mark.parametrize("name", ["the tool", "README.md", "SHARING.md"])
def test_it_has_no_comment_because_of_the_shell_of_a_mac(name):
    """zsh takes a pasted `#` for a command and `~15` for a folder. Of a block with "# ... expires
    in ~15 min" it ran nothing at all, so nobody could set up a Mac by hand."""
    text = _guide() if name == "the tool" else (REPO / name).read_text()
    block = re.search(r"```bash\n(export KB_(?:REST_URL|ENROL_CODE)=.*?)```", text, re.S).group(1)
    assert "kb-trust" in block and "#" not in block
