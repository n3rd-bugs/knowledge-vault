"""Names in capitals: only what a project's own files could contain is ever called invented.

The check knew this server's settings and applied them to every project: a constant of our
own code, a pin of a firmware project, a setting of a web project were all "invented". Such a
note feeds no topic summary, and triage is told that its names do not exist.
"""

from __future__ import annotations

import subprocess

import pytest

from kbcore import consolidation, extract_hygiene, ref_check
from kbcore.config import settings
from kbcore.ref_check import unresolved_refs
from kbworker.sessions import extract_and_ingest

# In two pieces, because the check reads this file too when it judges a note about the KB.
INVENTED = "KB_" + "NO_SUCH_KNOB"


@pytest.fixture
def acme(tmp_path, monkeypatch):
    """A known tree: one source file, a settings template, and a live settings file."""
    repo = tmp_path / "acme"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "pins.h").write_text("#define PUMP_PIN 4\n#define ACME_LIMIT 2\n")
    (repo / ".env.example").write_text("ACME_TOKEN=\n")
    (repo / ".env").write_text("ACME_LIVE_ONLY=1\n")
    monkeypatch.setattr(settings, "kb_git_repos", str(repo))
    return repo


def test_constants_and_settings_of_this_repository_are_not_invented():
    text = "MAX_QUOTE_CHARS bounds the repair, DB_SKIP_REASON the tests, KB_TOKEN the door."
    assert unresolved_refs(text, project="kb-system") == []


def test_a_note_about_the_kb_may_name_files_of_any_machine_but_no_invented_setting():
    """Such notes come from every machine that runs the hooks, also through the router."""
    text = (
        f"~/.zprofile and src/pins.h of the pump project call the flush hook in ~/.claude/hooks, "
        f"which reads {INVENTED}, KB_TOKEN and OLLAMA_FLASH_ATTENTION; Node.js is not needed."
    )
    assert unresolved_refs(text, project="kb-system") == [INVENTED]
    routed = extract_hygiene.evaluate(
        project="globex", title="flush hook", body=text, sender="owner"
    )
    assert routed.project == "kb-system"
    assert routed.unresolved_refs == [INVENTED]


def test_a_path_outside_the_tree_is_not_judged_by_it(acme):
    inside = f"{acme}/src/ghost.c"
    text = f"/usr/local/sbin/no-such-tool.sh calls {inside} and {acme}/src/pins.h"
    assert unresolved_refs(text, project="acme") == [inside]


def test_nothing_is_judged_for_a_project_whose_files_we_cannot_see():
    text = f"DATABASE_URL, NODE_ENV, GPIO_NUM_4, ESP_ERR_NO_MEM and {INVENTED}"
    assert unresolved_refs(text, project="globex") == []


def test_only_a_name_with_the_projects_own_prefix_is_judged(acme):
    def judged(name: str) -> bool:
        return unresolved_refs(f"it reads {name} at start", project="acme") == [name]

    assert judged("ACME_RETRIES")
    assert not judged("ACME_TOKEN") and not judged("ACME_LIMIT"), "a setting and a constant"
    for name in ("PUMP_COUNT", "NODE_ENV", "OLLAMA_NUM_PARALLEL", "GIT_DIR"):
        assert not judged(name), "somebody else's, for all we know"


def test_without_a_common_prefix_no_name_is_judged(acme):
    (acme / ".env.example").write_text("TOKEN_A=\nPORT_B=\nACME_TOKEN=\n")
    assert unresolved_refs("it reads ACME_RETRIES and PORT_C", project="acme") == []


def test_only_what_git_tracks_says_which_names_exist(acme):
    """Build output and private files are neither opened nor believed."""
    (acme / "notes.txt").write_text("ACME_COUNT is an idea for later")
    assert unresolved_refs("ACME_COUNT is 3", project="acme") == []  # no repository yet
    ref_check._names_in.cache_clear()
    for args in (["init", "-q"], ["add", "src", ".env.example"]):
        subprocess.run(["git", "-C", str(acme), *args], check=True)
    assert unresolved_refs("ACME_COUNT is 3", project="acme") == ["ACME_COUNT"]
    assert unresolved_refs("ACME_LIMIT is 4", project="acme") == []


def test_a_live_settings_file_is_never_opened(acme):
    assert unresolved_refs("set ACME_LIVE_ONLY", project="acme") == ["ACME_LIVE_ONLY"]


def test_a_note_with_a_constant_feeds_its_topic_summary(kb):
    text = "The pump sits on GPIO_NUM_4 and esp_wifi_start returns ESP_ERR_NO_MEM below 40 kB."
    items = [
        {
            "type": "gotcha",
            "title": "pump pin",
            "body": "The pump sits on GPIO_NUM_4; ESP_ERR_NO_MEM means less than 40 kB free.",
            "quote": "The pump sits on GPIO_NUM_4",
            "tags": ["domain:pump"],
        }
    ]
    assert extract_and_ingest(text, "globex", "test://refs", extractor=lambda _t: items) == (1, 0)
    (source,) = consolidation.active_items_with_tag("globex", "domain:pump")
    assert source["title"] == "pump pin"
