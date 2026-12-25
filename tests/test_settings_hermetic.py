"""Hermetic test settings and the documented runtime configuration."""

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

import kbcore.config as config
from kbcore.config import Settings, get_settings, settings
from tests.conftest import SESSION_DEFAULTS, SESSION_SETTINGS, TEST_OVERRIDES

ROOT = Path(__file__).resolve().parents[1]


def test_session_settings_use_only_deliberate_overrides():
    excluded = set(TEST_OVERRIDES) | {"kb_db_url", "kb_db_password"}
    assert {k: v for k, v in SESSION_SETTINGS.items() if k not in excluded} == {
        k: v for k, v in SESSION_DEFAULTS.items() if k not in excluded
    }
    assert {k: SESSION_SETTINGS[k] for k in TEST_OVERRIDES} == TEST_OVERRIDES
    # Keep the pre-import environment scrub in conftest complete as fields are added.
    assert all(
        k.startswith("kb_") or k in {"ollama_url", "google_client_id", "google_client_secret"}
        for k in Settings.model_fields
    )
    assert all(
        field.alias is None and field.validation_alias is None
        for field in Settings.model_fields.values()
    )


def test_every_setting_is_documented():
    text = (ROOT / ".env.example").read_text()
    keys = set(re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]*)\s*=", text, re.MULTILINE))
    fields = {name.upper() for name in Settings.model_fields}
    assert fields - {"KB_DB_SCHEMA"} <= keys
    shell_only = {"KB_UID", "KB_GID", "KB_SECRETS_RECIPIENT", "KB_SETTINGS_BACKUP_PATHS"}
    shell_only.add("KB_DB_SHARED_BUFFERS")  # docker-compose.yml
    assert {
        key for key in keys if key.startswith("KB_") and not key.startswith("KB_ARCHIVE_")
    } <= fields | shell_only


@pytest.mark.parametrize(
    ("setting", "services"),
    [
        ("KB_STATUS_DAYS", "kb-mcp kb-rest kb-web"),
        ("KB_SAID", "kb-mcp kb-web"),
        ("KB_LASTING_SHARE", "kb-rest"),
        ("KB_PROGRAM_TEXT", "kb-rest"),
        ("KB_REVIEW_BATCH_MAX", "kb-mcp"),
        ("KB_ANSWER_MACHINES", "kb-mcp kb-rest"),
        ("KB_SAVE_REQUEST_PROJECTS", "kb-rest"),
    ],
)
def test_the_template_says_what_makes_a_change_known_to_the_containers(setting, services):
    """They read it when they are created. Until then the list of KB_STATUS_DAYS stands still and
    looks as if nobody had answered, while `kb status` in a shell shows it."""
    text = (ROOT / ".env.example").read_text()
    (above,) = re.findall(rf"((?:^# .*\n)+)(?:# )?{setting}=", text, re.MULTILINE)
    assert f"`docker compose up -d --no-deps {services}`" in above.replace("\n# ", " ")
    if "kb-mcp" in services:
        assert "kb-mcp-public" in above
    if "kb status --fill" in above:
        assert above.index("docker compose") < above.index("kb status --fill"), "or a gap stays"


@pytest.mark.parametrize(
    "setting",
    "KB_STATUS_DAYS KB_SAID KB_ANSWER_MACHINES KB_PROGRAM_TEXT".split(),
)
def test_the_template_says_where_kb_worker_must_be_restarted(setting):
    """It reads the settings at its start only, and a pass on request runs in it: without a restart
    `kb consolidate-now` goes on with the old value, while the pass of the night has the new one."""
    text = (ROOT / ".env.example").read_text()
    (above,) = re.findall(rf"((?:^# .*\n)+)(?:# )?{setting}=", text, re.MULTILINE)
    own = re.split(r"^# [A-Z][A-Z0-9_]*=.*\n", above, flags=re.MULTILINE)[-1]
    assert "After a change restart kb-worker" in own.replace("\n# ", " ")


def test_the_template_says_at_its_head_when_a_change_counts():
    """For every setting without a sentence of its own, KB_JUDGE_QUICK and KB_DISK_ALERT_PCT for
    example: else a pass on request goes on with the old value and nobody sees why."""
    head = (ROOT / ".env.example").read_text().partition("\n\n")[0].replace("\n# ", " ")
    assert "`docker compose up -d` and `systemctl --user restart kb-worker`" in head
    assert "a pass on request (`kb consolidate-now`) runs in kb-worker" in head


def test_every_line_of_the_template_works_when_it_is_uncommented(tmp_path):
    """People take the `# ` away and save. Bash (the backup scripts) and python-dotenv (the
    services) must both read the line then, and to the same value. A comment that wraps into
    `# KB_SOMETHING=0 (see there).` stopped every backup and every service."""
    text = (ROOT / ".env.example").read_text()
    lines = [re.sub(r"^# (?=[A-Z][A-Z0-9_]*=)", "", line) for line in text.splitlines()]
    assert lines != text.splitlines()
    path = tmp_path / "all.env"
    path.write_text("\n".join(lines) + "\n")
    names = sorted({line.split("=", 1)[0] for line in lines if re.match(r"[A-Z][A-Z0-9_]*=", line)})
    script = f'set -a; . "{path}"; set +a; for n in {" ".join(names)}; do echo "$n=${{!n}}"; done'
    ran = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        env={"PATH": "/usr/bin:/bin", "HOME": "/home/x"},
        capture_output=True,
        text=True,
    )
    assert ran.returncode == 0, ran.stderr
    in_bash = dict(line.split("=", 1) for line in ran.stdout.splitlines() if "=" in line)
    in_python = dotenv_values(path, interpolate=False)
    differ = {n for n in names if in_bash[n] != (in_python[n] or "").replace("~", "/home/x", 1)}
    # bash keeps the backslash of `\\n`, python-dotenv turns it into a line break
    assert differ <= {"KB_EMBED_QUERY_PREFIX"}, differ
    Settings(_env_file=path)


def test_env_file_switch(monkeypatch, tmp_path):
    path = tmp_path / "settings.env"
    path.write_text("KB_PORT=12345\n")
    try:
        (tmp_path / ".env").write_text("KB_PORT=12346\n")
        monkeypatch.setattr(config, "_REPO_ROOT", tmp_path)
        monkeypatch.delenv("KB_ENV_FILE")
        get_settings.cache_clear()
        assert get_settings().kb_port == 12346
        monkeypatch.setenv("KB_ENV_FILE", str(path))
        get_settings.cache_clear()
        assert get_settings().kb_port == 12345
        for value in ("", "/dev/null"):
            monkeypatch.setenv("KB_ENV_FILE", value)
            get_settings.cache_clear()
            assert get_settings().kb_port == Settings(_env_file=None).kb_port
    finally:
        get_settings.cache_clear()


def test_child_settings_file_is_private():
    path = Path(os.environ["KB_ENV_FILE"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not any(name.upper() == "KB_DB_PASSWORD" for name in os.environ)
    child_settings = Settings(_env_file=path)
    assert child_settings.kb_db_password == SESSION_SETTINGS["kb_db_password"]
    assert child_settings.kb_db_url == SESSION_SETTINGS["kb_db_url"]


def test_children_never_reach_the_live_data_dirs():
    """A child process (kb-mcp in the smoke test, a script) reads only the test settings
    file, so its data directories must come from there, never from the ~/kb defaults."""
    child_settings = Settings(_env_file=Path(os.environ["KB_ENV_FILE"]))
    live = Path("~/kb").expanduser().resolve()
    for name in ("kb_inbox", "kb_raw", "kb_backups", "kb_state_dir"):
        path = getattr(child_settings, name).expanduser().resolve()
        assert path == Path(TEST_OVERRIDES[name]).resolve()
        assert path.is_dir()
        assert live not in path.parents and path != live


def test_children_never_reach_the_live_model():
    child_settings = Settings(_env_file=Path(os.environ["KB_ENV_FILE"]))
    assert child_settings.ollama_url == child_settings.embed_url == TEST_OVERRIDES["ollama_url"]
    assert child_settings.ollama_url != SESSION_DEFAULTS["ollama_url"]


def test_the_settings_object_never_prints_what_it_holds(monkeypatch):
    """Not in a message, not in a log line, and not in the error of a test that names a setting
    that does not exist: that one printed the live database password."""
    secret = "kbtest-" + "9" * 20
    monkeypatch.setattr(settings, "kb_db_password", secret)
    shown = [repr(settings), str(settings), f"{settings}", f"{[settings]}", repr({"s": settings})]
    with pytest.raises(AttributeError) as error:
        monkeypatch.setattr(settings, "kb_no_such_setting", 1)
    shown.append(str(error.value))
    assert "kb_no_such_setting" in shown[-1]
    assert not [text for text in shown if secret in text or "password" in text.lower()]
