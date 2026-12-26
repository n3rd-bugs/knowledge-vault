"""Signed releases of the session hooks: kbcore.hook_release, its routes and its commands.

Every signature here is made and checked by the real ssh-keygen. What a machine does with a
release is in tests/test_hook_update.py.
"""

from __future__ import annotations

import hashlib
import random
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kbcli.main import app
from kbcore import hook_release, principals, scope, setup_manifest
from kbcore.config import settings
from kbcore.errors import InvalidOperation, KBError
from kbrest.server import create_app

DAY = 86_400


@pytest.fixture()
def shelf(monkeypatch, tmp_path):
    """An empty folder of releases, no key yet, and hook files that a test may change."""
    assets = tmp_path / "assets"
    shutil.copytree(setup_manifest.SETUP_ASSETS, assets)
    monkeypatch.setattr(setup_manifest, "SETUP_ASSETS", assets)
    monkeypatch.setattr(settings, "kb_hook_releases", tmp_path / "releases")
    monkeypatch.setattr(settings, "kb_hook_signing_key", tmp_path / "secret" / "hook-release.key")
    (tmp_path / "secret").mkdir()
    return tmp_path


def _change(name: str = "update.sh") -> None:
    with (setup_manifest.SETUP_ASSETS / name).open("a") as script:
        script.write("# changed\n")


def _accepts(signed: bytes, signer: str, tmp_path) -> bool:
    """What update.sh asks ssh-keygen."""
    text, mark, signature = signed.partition(b"-----BEGIN SSH SIGNATURE-----\n")
    (tmp_path / "sig").write_bytes(mark + signature)
    (tmp_path / "pin").write_text(signer)
    check = "ssh-keygen -Y verify -f pin -I kb-hooks -n kb-hook-release-v1 -s sig".split()
    return subprocess.run(check, input=text, cwd=tmp_path, capture_output=True).returncode == 0


def test_a_release_is_a_signed_list_beside_its_files(shelf):
    release = hook_release.publish()
    signed = hook_release.signed_list(release)
    text = signed.partition(b"-----BEGIN")[0].decode()
    lines = text.splitlines()
    assert lines[:4] == [
        "kb-hook-release 1",
        f"released {release.released}",
        f"version {setup_manifest.version()}",
        "stable no",
    ]
    assert len(lines) == 4 + len(setup_manifest.SETUP_SCRIPTS)
    for line in lines[4:]:
        word, digest, name = line.split(" ")
        body = hook_release.signed_file(release.released, name)
        assert word == "file" and hashlib.sha256(body).hexdigest() == digest
    signer = hook_release.signer()
    assert _accepts(signed, signer, shelf)
    assert not _accepts(signed.replace(b"stable no", b"stable yes"), signer, shelf)


def test_the_key_stays_out_of_the_folder_that_is_handed_out(shelf):
    hook_release.publish()
    key = settings.kb_hook_signing_key
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    secret = key.read_bytes()
    for path in settings.kb_hook_releases.rglob("*"):
        assert path.is_dir() or (b"PRIVATE" not in path.read_bytes() and secret != path)
    assert not hook_release.signer().startswith("-----")


def test_only_changed_files_make_a_new_release(shelf):
    first = hook_release.publish()
    assert hook_release.publish() is None
    _change()
    second = hook_release.publish()
    assert second.version != first.version
    assert second.released > first.released, "also within the same second: the name is the order"
    assert [r.released for r in hook_release.releases()] == [second.released, first.released]


def test_stable_sends_the_same_files_out_at_once(shelf):
    first = hook_release.publish()
    now = first.released + 60
    assert hook_release.offered(now=now) is None, "a week has not passed"
    stable = hook_release.publish(stable=True)
    assert stable.version == first.version
    assert hook_release.offered(now=now) == stable
    assert hook_release.publish(stable=True) is None, "they are stable already"


def test_what_a_machine_is_offered(shelf):
    old = hook_release.publish()
    _change()
    new = hook_release.publish()
    assert hook_release.offered(days=0, now=new.released) == new
    assert hook_release.offered(now=old.released + 7 * DAY - 1) is None
    assert hook_release.offered(now=old.released + 7 * DAY) == old
    assert hook_release.offered(now=new.released + 7 * DAY) == new

    hook_release.withdraw(new.released)
    assert hook_release.offered(now=new.released + 30 * DAY) == old
    assert hook_release.offered(days=0, now=new.released) == old
    assert hook_release.signed_file(new.released, "update.sh") is None
    assert hook_release.publish() is None, "the next deploy does not bring them back"
    again = hook_release.publish(stable=True)
    assert again.version == new.version and hook_release.offered(now=again.released) == again
    with pytest.raises(InvalidOperation, match="no hook release 1234567890"):
        hook_release.withdraw(1_234_567_890)


@pytest.fixture()
def deploy(kb, shelf, monkeypatch):
    """What `make deploy` prints when it signs ``script`` as the update.sh of that day."""

    def signs(day: float, script: str, *flags: str) -> str:
        monkeypatch.setattr(hook_release.time, "time", lambda: _at(day))
        (setup_manifest.SETUP_ASSETS / "update.sh").write_text(f"# {script}\n")
        only = ("--only", setup_manifest.version())
        done = CliRunner().invoke(app, ["hooks", "release", *only, *flags])
        assert done.exit_code == 0, done.output
        return done.output

    return signs


def _at(day: float) -> int:
    return int(1_800_000_000 + day * DAY)


def test_a_release_names_the_older_ones_that_still_go_out(deploy):
    """A repair is installed a week after it was signed, and what it repairs before that."""

    def named(said: str) -> list[int]:
        rows = [line for line in said.splitlines() if " still goes out on " in line]
        for row in rows:
            command, number = row.rsplit(" ", 1)
            assert command.endswith(": uv run kb hooks withdraw") and f"release {number} (" in row
        return [int(row.rsplit(" ", 1)[1]) for row in rows]

    assert named(deploy(0, "good")) == []
    assert named(deploy(10, "bad")) == [], "the good one is with the machines already"
    said = deploy(12, "repaired")
    good, bad = _at(0), _at(10)
    assert named(said) == [bad]
    assert f"(version {hook_release.releases()[1].version}) still goes out on 2027-02-01 " in said
    assert named(deploy(13, "more")) == [_at(12), bad]
    hook_release.withdraw(bad)
    assert named(deploy(14, "and more")) == [_at(13), _at(12)]
    assert named(deploy(15, "urgent", "--stable")) == [], "it overtakes them all"
    assert hook_release.offered(now=_at(18)).released == _at(15) > good


def test_a_repair_names_the_release_that_machines_are_just_installing(deploy):
    """A fault often shows when the scripts reach the first machines, and a stable release reaches
    all of them within a day. The others go on to get it until the repair is a week old."""

    def goes_out_now(said: str, day: float) -> bool:
        *_, row = [line for line in said.splitlines() if "still goes out" in line] or [""]
        return f"older release {_at(day)} (" in row and row.endswith(
            f" still goes out now. If it is bad: uv run kb hooks withdraw {_at(day)}"
        )

    deploy(0, "good")
    deploy(10, "bad")
    assert goes_out_now(deploy(17.5, "repaired"), 10)
    assert hook_release.offered(now=_at(24)).released == _at(10), "it is right"
    deploy(30, "urgent", "--stable")
    assert goes_out_now(deploy(31.9, "and repaired"), 30)

    deploy(50, "bad again")
    assert not goes_out_now(deploy(59, "and better"), 50), "machines had two days to install it"
    deploy(70, "urgent again", "--stable")
    assert not goes_out_now(deploy(72, "and better still"), 70)

    deploy(80, "bad for the last time")
    deploy(85, "no better")
    said = deploy(87.5, "repaired for good")
    assert goes_out_now(said, 80) and f"withdraw {_at(85)}\n" in said, "both of them go out"


def test_the_way_back_to_the_scripts_from_before_takes_back_what_came_between(deploy):
    deploy(0, "good")
    deploy(5, "bad")
    deploy(6, "worse")
    said = deploy(7, "good")
    assert "still goes out" not in said
    back, worse, bad, good = hook_release.releases()
    assert back.version == good.version
    for day in (7, 12, 13, 13.9):
        assert hook_release.offered(now=_at(day)) == good, f"day {day}"
    assert hook_release.offered(now=_at(14)) == back
    assert hook_release.offered(days=0, now=_at(7)) == back
    states = [row.split("  ")[3] for row in _hooks("list").splitlines()]
    assert states[1:] == ["taken back", "taken back", "machines get this one"]

    hook_release.withdraw(back.released)
    assert hook_release.offered(now=_at(30)) == good, "that does not make them good again"
    deploy(31, "bad")
    assert hook_release.offered(now=_at(38)).released == _at(31), "to sign them again does"


def test_nobody_is_behind_a_release_that_was_taken_back(deploy):
    """The morning message measures machines by what they could install."""
    deploy(0, "first")
    first = setup_manifest.version()
    deploy(10, "good")
    deploy(12, "urgent", "--stable")
    urgent = setup_manifest.version()
    assert first not in hook_release.current_versions(now=_at(14.5)), "two days to install it"
    deploy(13, "good")
    current = hook_release.current_versions(now=_at(14.5))
    assert first in current, "nobody gets the urgent one any more, and the good one is not due"
    assert urgent in current, "and who has it waits for the way back"
    assert hook_release.current_versions(now=_at(22.5)) == {setup_manifest.version()}


def _hooks(*args: str) -> str:
    done = CliRunner().invoke(app, ["hooks", *args])
    assert done.exit_code == 0, done.output
    return done.output


def test_a_withdrawal_names_what_it_does_not_stop(deploy, monkeypatch):
    """`--stable` releases the same scripts a second time. Without that one, the first goes on to
    the machines on its own day, and so does whatever a stable release had overtaken."""

    def withdrawn(day: float, number: int) -> list[str]:
        monkeypatch.setattr(hook_release.time, "time", lambda: _at(day))
        return _hooks("withdraw", str(number)).splitlines()[1:]

    def goes_out(age: str, day: int, when: str) -> str:
        version = next(r.version for r in hook_release.releases() if r.released == _at(day))
        return (
            f"hooks: the {age} release {_at(day)} (version {version}) still goes out {when}. "
            f"If it is bad: uv run kb hooks withdraw {_at(day)}"
        )

    deploy(0, "good")
    deploy(10, "bad")
    deploy(11, "bad", "--stable")
    assert withdrawn(12, _at(11)) == [goes_out("older", 10, "on 2027-02-01 08:00 UTC")]
    assert hook_release.offered(now=_at(17)).released == _at(10), "it is right"
    assert withdrawn(18, _at(10)) == [], "the good one is with the machines"
    assert hook_release.offered(now=_at(18)).released == _at(0)

    deploy(20, "bad again")
    deploy(21, "no better", "--stable")
    deploy(22, "repaired")
    assert withdrawn(23, _at(21)) == [goes_out("older", 20, "on 2027-02-11 08:00 UTC")]
    assert withdrawn(23, _at(20)) == [], "the repair is meant to go out"

    deploy(30, "urgent")
    deploy(31, "urgent", "--stable")
    assert withdrawn(40, _at(30)) == [goes_out("newer", 31, "now")]
    assert withdrawn(40, _at(31)) == []

    deploy(50, "no good either")
    deploy(53, "another try")
    deploy(55, "no good either")
    assert withdrawn(56, _at(50)) == [goes_out("newer", 55, "on 2027-03-18 08:00 UTC")]


def test_a_withdrawal_names_what_goes_out_in_its_place(deploy, monkeypatch):
    """A repair that was marked as stable overtakes the bad release, and nobody hears of that one
    again. Without the repair it goes out at once if its own day has passed."""

    def withdrawn(day: float, number: int) -> str:
        monkeypatch.setattr(hook_release.time, "time", lambda: _at(day))
        return _hooks("withdraw", str(number)).partition("\n")[2]

    def goes_out_now(said: str, day: float) -> bool:
        return said.startswith(f"hooks: the older release {_at(day)} (") and said.endswith(
            f" still goes out now. If it is bad: uv run kb hooks withdraw {_at(day)}\n"
        )

    deploy(0, "good")
    deploy(10, "bad")
    deploy(12, "no better", "--stable")
    assert goes_out_now(withdrawn(20, _at(12)), 10)
    assert hook_release.offered(now=_at(20)).released == _at(10), "it is right"
    deploy(21, "repaired", "--stable")
    assert withdrawn(22, _at(10)) == "", "the repair is meant to go out"

    deploy(30, "bad again")
    deploy(31.5, "no better either")
    assert goes_out_now(withdrawn(45, _at(31.5)), 30), "machines had a day and a half to install it"
    deploy(50, "bad once more")
    deploy(52, "no better still")
    assert withdrawn(65, _at(52)) == "", "they had two days"

    deploy(70, "bad for the last time")
    deploy(75, "no better at all")
    assert goes_out_now(withdrawn(78, _at(75)), 70), "they are just installing it"


def test_the_list_says_what_machines_get_and_when(deploy):
    """A release that a stable one has overtaken waits for nothing: no machine will get it."""
    deploy(0, "first")
    deploy(8, "second")
    deploy(9, "urgent", "--stable")
    deploy(10, "third")
    states = [row.split("  ", 3)[3] for row in _hooks("list").splitlines()]
    assert states == ["waits until 2027-02-01 08:00 UTC", "stable, machines get this one", "", ""]


@pytest.mark.parametrize("ways_back", [0, 0.3])
def test_every_change_that_lasts_a_week_arrives_and_no_other(shelf, ways_back):
    """A deploy every two or three days, and in the second run now and then one that goes back to
    earlier scripts. The machine does what update.sh does."""
    dice = random.Random(3)
    signed: list[hook_release.Release] = []
    has = None

    def undone(one: hook_release.Release) -> bool:
        before = {r.version for r in signed if r.released < one.released}
        after = {r.version for r in signed if r.released > one.released}
        return bool(before & after - {one.version})

    for day in range(100):
        if day % 5 in (0, 2) and day < 90:
            version = f"{day:012x}"
            if signed and dice.random() < ways_back:
                version = dice.choice(signed[-4:]).version
            if not signed or version != signed[-1].version:
                files = {"update.sh": "0" * 64}
                signed.append(hook_release.Release(_at(day), version, False, files))
                signed[-1].folder.mkdir(parents=True)
                (signed[-1].folder / "release").write_text(
                    hook_release._list(signed[-1]) + "-----BEGIN SSH SIGNATURE-----\n"
                )
        offer = hook_release.offered(now=_at(day))
        if offer and (has is None or offer.released > has.released):
            has = offer
            assert not undone(has), "it had been taken back"
        due = [one for one in signed if one.released <= _at(day - 7) and not undone(one)]
        assert not due or has.released >= due[-1].released, "it arrives on its day"
    assert has.version == signed[-1].version
    assert (len({one.version for one in signed}) < len(signed)) == bool(ways_back), "the premise"


def test_another_key_is_never_taken_in_passing(shelf):
    """Every machine knows the first one, and would refuse all that another key signs."""
    hook_release.publish()
    _change()
    key = settings.kb_hook_signing_key
    kept = key.read_bytes()
    key.unlink()
    with pytest.raises(InvalidOperation, match="bring it back from the copy of the settings"):
        hook_release.publish()
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    with pytest.raises(InvalidOperation, match="is not the key that the machines know"):
        hook_release.publish()
    assert len(hook_release.releases()) == 1

    key.with_name("hook-release.key.pub").unlink()
    key.write_bytes(kept)
    key.chmod(0o600)
    assert hook_release.publish() is not None


def _git(folder: Path, *args: str) -> str:
    command = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run([*command, *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def checkout(shelf, monkeypatch):
    """The key lies in a checkout of a version that does not know it yet: no .gitignore names it."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = shelf / "repo"
    _git(shelf, "init", "-q", "--template=", str(repo))
    _git(repo, "commit", "-q", "--allow-empty", "-m", "older")
    monkeypatch.setattr(settings, "kb_hook_signing_key", repo / "hook-release.key")
    return repo


def test_a_relative_key_path_counts_from_the_repository(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "kb_hook_signing_key", Path("keys/own.key"))
    assert hook_release._signing_key() == Path(__file__).resolve().parents[1] / "keys/own.key"


def test_git_overlooks_the_key_in_every_version_of_the_checkout(checkout):
    hook_release.publish()
    assert (checkout / "hook-release.key").exists()
    assert _git(checkout, "status", "--porcelain") == ""

    exclude = checkout / ".git" / "info" / "exclude"
    exclude.write_text("*.swp")  # another clone, and the key from the copy of the settings
    for _ in range(2):
        _change()
        hook_release.publish()
    assert exclude.read_text() == "*.swp\nhook-release.key*\n", "once, and on a line of its own"


def test_git_overlooks_a_key_that_lies_in_a_worktree(checkout, monkeypatch):
    tree = checkout.parent / "tree"
    _git(checkout, "worktree", "add", "-q", "--detach", str(tree))
    monkeypatch.setattr(settings, "kb_hook_signing_key", tree / "hook-release.key")
    hook_release.publish()
    assert (tree / "hook-release.key").exists() and _git(tree, "status", "--porcelain") == ""


def test_a_server_without_git_signs_all_the_same(checkout, monkeypatch, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "ssh-keygen").symlink_to(shutil.which("ssh-keygen"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    assert shutil.which("git") is None
    assert hook_release.publish() is not None


def test_a_missing_file_makes_no_release(shelf):
    (setup_manifest.SETUP_ASSETS / "kb-selftest.sh").unlink()
    with pytest.raises(InvalidOperation, match=r"missing: kb-selftest\.sh"):
        hook_release.publish()
    assert hook_release.releases() == []


def test_only_what_went_live_is_signed(shelf):
    """Somebody may merge between the build and the signature of a deploy."""
    live = setup_manifest.version()
    _change()
    with pytest.raises(InvalidOperation, match=f"what went live is {live}"):
        hook_release.publish(only=live)
    assert hook_release.releases() == []
    assert hook_release.publish(only=setup_manifest.version()) is not None


def test_a_file_that_changes_meanwhile_is_not_signed(shelf, monkeypatch):
    """Machines would refuse such a release as tampered with, and the next deploy would find
    nothing new to sign."""

    def edited(source, target):
        Path(target).write_bytes(Path(source).read_bytes() + b"# saved just now\n")

    monkeypatch.setattr(hook_release.shutil, "copyfile", edited)
    with pytest.raises(InvalidOperation, match="changed while it was being signed"):
        hook_release.publish()
    assert hook_release.releases() == []


def test_a_script_that_no_machine_would_take_is_not_signed(shelf, monkeypatch):
    (setup_manifest.SETUP_ASSETS / "kb_usage.sh").write_text("exit 0\n")
    names = setup_manifest.SETUP_SCRIPTS | {"kb_usage.sh"}
    monkeypatch.setattr(setup_manifest, "SETUP_SCRIPTS", names)
    with pytest.raises(InvalidOperation, match=r"would refuse this list.*kb_usage\.sh"):
        hook_release.publish()
    assert [p.name for p in settings.kb_hook_releases.iterdir()] == [hook_release.SIGNER]


def test_served_but_not_signed(shelf):
    assert not hook_release.unsigned(), "a KB without a place for releases"
    settings.kb_hook_releases.mkdir()
    assert hook_release.unsigned(), "the first deploy ended before it signed"
    first = hook_release.publish()
    assert not hook_release.unsigned()
    hook_release.withdraw(first.released)
    assert not hook_release.unsigned(), "withdrawn on purpose"

    script = setup_manifest.SETUP_ASSETS / "update.sh"
    before = script.read_text()
    _change()
    assert hook_release.unsigned()
    hook_release.publish()
    assert not hook_release.unsigned()
    script.write_text(before)
    assert hook_release.unsigned(), "machines go on to what was changed back"
    hook_release.publish()
    assert not hook_release.unsigned()


def test_a_release_that_fails_half_way_leaves_nothing(shelf, monkeypatch):
    def broken(*_args) -> bytes:
        raise InvalidOperation("ssh-keygen failed")

    monkeypatch.setattr(hook_release, "_sign", broken)
    with pytest.raises(InvalidOperation):
        hook_release.publish()
    assert [p.name for p in settings.kb_hook_releases.iterdir()] == [hook_release.SIGNER]


def test_only_a_folder_that_is_what_its_list_says_counts(shelf):
    release = hook_release.publish()
    shelf_dir = settings.kb_hook_releases
    shutil.copytree(release.folder, shelf_dir / str(release.released + 5))
    (shelf_dir / "1700000000").mkdir()
    odd = shutil.copytree(release.folder, shelf_dir / "1700000001")
    text = (odd / "release").read_text().replace(str(release.released), "1700000001")
    (odd / "release").write_text(text.replace(" update.sh\n", " ../update.sh\n"))
    assert hook_release.releases() == [release]


def test_the_hook_rig_hands_out_the_same_kind_of_release(shelf, monkeypatch):
    """update.sh is tested on other machines against a stub (tests/hookrig), which must not drift
    from what is really signed."""
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "hookrig"))
    import stub_releases

    stub = stub_releases.Releases(setup_manifest.SETUP_ASSETS, setup_manifest.SETUP_SCRIPTS)
    assert stub.signer() is None and stub.offered(0) is None
    made = stub.make({"age_days": 8})
    ours = hook_release.Release(
        made["released"], setup_manifest.version(), False, setup_manifest.manifest()["files"]
    )
    text = stub.offered(7).partition(b"-----BEGIN")[0].decode()
    assert text == hook_release._list(ours) and hook_release._LIST.match(stub.offered(7).decode())
    assert _accepts(stub.offered(7), stub.signer().decode(), shelf)
    assert stub.offered(9) is None
    body = (setup_manifest.SETUP_ASSETS / "update.sh").read_bytes()
    assert stub.file(str(made["released"]), "update.sh") == body

    made = stub.make({"age_days": 7.5, "stranger": True, "alter": "update.sh"})
    assert not _accepts(stub.offered(7), stub.signer().decode(), shelf)
    assert stub.file(str(made["released"]), "update.sh") != body
    hook_release.publish()
    real, own = hook_release.signer().split(), stub.signer().decode().split()
    assert own[:-1] == real[:-1] and len(own[-1]) == len(real[-1])


def test_only_the_owner_signs(kb, shelf):
    principals.create_principal("a-machine", kind="token", role="contributor")
    release = hook_release.publish()
    _change()
    with scope.use_principal(principals.resolve_name("a-machine")):
        for act in (hook_release.publish, lambda: hook_release.withdraw(release.released)):
            with pytest.raises(KBError):
                act()
    assert hook_release.releases() == [release]


@pytest.fixture()
def client(kb):
    return TestClient(create_app(), headers={"Authorization": f"Bearer {settings.kb_token}"})


def test_the_routes_hand_out_what_was_signed(client, shelf):
    for path in ("signer", "release", "release/1700000000/update.sh"):
        assert client.get(f"/api/setup/{path}").status_code == 404, "nothing is signed yet"

    release = hook_release.publish()
    assert client.get("/api/setup/signer").text == hook_release.signer()
    assert client.get("/api/setup/release").status_code == 404, "a week has not passed"
    newest = client.get("/api/setup/release?days=0")
    assert newest.content == hook_release.signed_list(release)
    assert _accepts(newest.content, client.get("/api/setup/signer").text, shelf)

    folder = f"/api/setup/release/{release.released}"
    script = client.get(f"{folder}/update.sh")
    assert script.content == (setup_manifest.SETUP_ASSETS / "update.sh").read_bytes()
    for name in ("release", "withdrawn", "..%2fsigner", "nothing.sh"):
        assert client.get(f"{folder}/{name}").status_code == 404
    hook_release.withdraw(release.released)
    assert client.get("/api/setup/release?days=0").status_code == 404
    assert client.get(f"{folder}/update.sh").status_code == 404


def test_the_commands(kb, shelf):
    def kb_hooks(*args: str) -> str:
        done = CliRunner().invoke(app, ["hooks", *args])
        assert done.exit_code == 0, done.output
        return done.output

    assert "no signed release yet" in kb_hooks("list")
    said = kb_hooks("release")
    release = hook_release.releases()[0]
    assert f"released {release.released} (version {release.version}); machines install from" in said
    assert "unchanged since the last release" in kb_hooks("release")
    assert "waits until" in kb_hooks("list")
    assert "machines install at once" in kb_hooks("release", "--stable")
    rows = kb_hooks("list").splitlines()
    assert rows[0].endswith("stable, machines get this one") and len(rows) == 2
    kb_hooks("withdraw", rows[0].split()[0])
    assert kb_hooks("list").splitlines()[0].endswith("withdrawn")
    refused = CliRunner().invoke(app, ["hooks", "withdraw", "1700000000"])
    assert refused.exit_code == 1 and "no hook release" in refused.output
