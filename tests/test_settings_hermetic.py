"""Hermetic test settings and the documented runtime configuration."""

import os
import re
import stat
from pathlib import Path

import kbcore.config as config
from kbcore.config import Settings, get_settings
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
    assert {
        key for key in keys if key.startswith("KB_") and not key.startswith("KB_ARCHIVE_")
    } <= fields | shell_only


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
