"""Nothing that belongs to ONE server may be fixed in what every server runs (docs/INSTALL.md).

Addresses, the owner's email and home directories come from .env. The services outside the
machine are opt-in, so an unedited .env.example exposes nothing.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from kbcore import eval_golden, eval_harness
from kbcore.config import Settings

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES: dict[str, dict] = COMPOSE["services"]
LOCAL = {"db", "kb-mcp", "kb-rest", "kb-web"}


def _example() -> dict[str, str]:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    return dict(ln.split("=", 1) for ln in lines if re.match(r"^[A-Z][A-Z0-9_]*=", ln))


def _strings(node: object) -> list[str]:
    if isinstance(node, dict):
        return [s for k, v in node.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return [str(node)]


def test_compose_names_no_address_email_or_home_directory():
    fixed = [s for s in _strings(SERVICES) if re.search(r"https://|@[\w-]+\.\w|/home/(?!app\b)", s)]
    assert [s for s in fixed if not s.startswith("postgresql://kb@db:")] == []


def test_only_the_local_services_start_without_a_profile():
    assert {name for name, svc in SERVICES.items() if not svc.get("profiles")} == LOCAL
    assert _example()["COMPOSE_PROFILES"] == ""


def test_published_ports_are_on_loopback():
    ports = [p for svc in SERVICES.values() for p in svc.get("ports", [])]
    assert ports and all(p.startswith("127.0.0.1:") for p in ports)


def test_a_local_service_needs_no_secret_file_besides_env():
    for name in LOCAL:
        files = SERVICES[name].get("env_file", [])
        required = [f for f in files if isinstance(f, str) or f.get("required", True)]
        assert required in ([], [".env"]), name


def test_the_archive_has_the_same_path_inside_and_outside():
    """sources.raw_path is absolute: a container that sees it elsewhere cannot read it."""
    for name, svc in SERVICES.items():
        for volume in svc.get("volumes", []):
            if "/kb/raw" in volume:
                outside, inside, _mode = volume.split(":")
                assert outside == inside == svc["environment"]["KB_RAW"], name


def test_the_database_gets_the_memory_that_the_settings_name():
    """The image's 128 MB held less than one search reads (KB 116532). A server without the
    setting gets what the example says."""
    command = SERVICES["db"]["command"]
    default = _example()["KB_DB_SHARED_BUFFERS"]
    assert command == ["postgres", "-c", f"shared_buffers=${{KB_DB_SHARED_BUFFERS:-{default}}}"]
    assert re.fullmatch(r"\d+[MG]B", default)


def test_defaults_name_no_home_directory():
    for path in sorted((ROOT / "src" / "kbcore").glob("config*.py")):
        assert not re.search(r"[\"']/home/", path.read_text(encoding="utf-8")), path.name
    assert Settings.model_fields["kb_power_db"].default == ""


def test_the_example_keeps_the_embedder_and_its_prefix_together():
    """The prefix default is made for the default model; a different model needs its own."""
    example = _example()
    assert example["KB_EMBED_MODEL"] == Settings.model_fields["kb_embed_model"].default
    assert "KB_EMBED_QUERY_PREFIX" not in example


def test_the_example_test_set_is_valid():
    cases = eval_harness.load_golden(ROOT / "eval" / "golden.example.yaml")
    assert len(cases) == 3
    for case in cases:
        assert case["q"]
        assert set(case) <= eval_golden.CASE_KEYS
        assert set(case.get("kwargs", {})) <= eval_golden.ALLOWED_CASE_KWARGS


def test_the_image_does_not_depend_on_the_checkouts_file_modes():
    """A clone under umask 077 stopped all four services: they do not run as root."""
    steps = [ln for ln in (ROOT / "Dockerfile").read_text().splitlines() if ln.strip()]
    copied = max(i for i, ln in enumerate(steps) if ln.startswith("COPY "))
    readable = [i for i, ln in enumerate(steps) if ln.startswith("RUN chmod -R a+rX src vendor ")]
    assert readable and readable[0] > copied


def test_the_image_brings_the_vocabulary_along():
    """A download of 1.7 MB in every build took two minutes on a busy line, 26 December 2026. And
    a change of the file alone has to make a new image."""
    steps = (ROOT / "Dockerfile").read_text().splitlines()
    assert "COPY vendor ./vendor" in steps
    assert 'RUN --network=none python -c "import kbcore.chunk"' in steps
    assert "TIKTOKEN_CACHE_DIR" not in "".join(steps), "the default of kbcore.chunk is that folder"
    assert "BUILD_INPUTS=(src vendor " in (ROOT / "scripts" / "deploy.sh").read_text()
