"""kbcore.ref_check — flag identifiers an extracted item invented (audit 2026-07-26).

Four of the confirmed errors in the code-grounded audit of 30 machine-extracted
items were INVENTED IDENTIFIERS inside otherwise-correct knowledge: a file that
does not exist (``ingester.py``), a directory that does not exist (``~/bin``), an
env var that is not in the config. The surrounding claim was
right, so rejecting the item would have destroyed real knowledge — hence this
check NEVER strips and NEVER rejects. It stamps ``meta.unresolved_refs`` and
rides the review-queue detail, so the human reviewer and the triage LLM see
exactly which token failed to resolve.

Resolution targets (cheap, no network, cached per process): the tree of the
project that the knowledge is about, the installed Claude Code hooks dir, and the
kbcore settings field names.

NAMES IN CAPITALS look the same whether they are a setting, a constant in the code or
the setting of something else. The check used to know this server's settings only and
applied them to every project, so it called ``GPIO_NUM_4`` and each constant of our own
code invented; a flagged item never feeds a topic summary, and triage reads that its
names do not exist. Now a name is judged only when it carries the prefix that the
project gives its own settings (``KB_`` here), and against the whole tree.

DELIBERATE SCOPE-DOWN: these names must contain an UNDERSCORE. The audit
brief's ``\\b[A-Z][A-Z0-9_]{3,}\\b`` also matches every acronym and part number in
the corpus (JSON, HTTP, DRV8706, README), and that noise would be actively
harmful — kbcore.consolidation excludes any item carrying ``unresolved_refs``
from summary sources, so a flood of acronym false-positives would starve the
summaries.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from kbcore.project_router import KB_TOOLING_PROJECT

# Repo root is two levels up from src/kbcore/ref_check.py (same derivation as
# kbcore.config._REPO_ROOT — a code-relative path, never a configured one).
_REPO_ROOT = Path(__file__).resolve().parents[2]
# Where the kb-session-flush skill installs its hooks. Overridable per call so
# tests never depend on the developer's home directory.
_HOOKS_DIR = Path.home() / ".claude" / "hooks"

MAX_REFS = 12  # cap the stamped list: meta/detail must stay small

_SKIP_DIRS = frozenset(
    {".git", ".venv", "venv", "__pycache__", "node_modules", ".ruff_cache",
     ".pytest_cache", "backups", "logs", ".mypy_cache", "dist", "build"}
)  # fmt: skip

_SOURCE_FILE = re.compile(
    r"(?<![\w./~-])[\w./~-]+\.(?:py|sh|ts|js|c|h|sql|yml|yaml)\b", re.IGNORECASE
)
_REPO_PATH = re.compile(r"(?<![\w./-])src/[\w./-]+")
_HOME_PATH = re.compile(r"~/[\w./-]+")
# Env-var shape, underscore REQUIRED (see the module docstring's scope-down note).
_ENV_VAR = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_MAX_FILE_BYTES = 1_000_000  # a larger file is data, not a place where a name is defined

_TRAILING = ".,;:!?)]}\"'`>"


@lru_cache(maxsize=4)
def _repo_index(root: str) -> tuple[frozenset[str], frozenset[str]]:
    """``(relative posix paths, basenames)`` of every file under ``root``.

    Cached per process: the nightly drain resolves thousands of tokens against
    the same tree, and a fresh walk per item would dominate extraction cost.
    """
    rel: set[str] = set()
    names: set[str] = set()
    base = Path(root)
    if not base.is_dir():
        return frozenset(), frozenset()
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        here = Path(dirpath)
        for fn in filenames:
            names.add(fn)
            rel.add((here / fn).relative_to(base).as_posix())
    return frozenset(rel), frozenset(names)


@lru_cache(maxsize=4)
def _hooks_index(hooks_dir: str) -> frozenset[str]:
    """Basenames installed in the Claude Code hooks dir (empty when absent)."""
    d = Path(hooks_dir)
    if not d.is_dir():
        return frozenset()
    return frozenset(p.name for p in d.iterdir() if p.is_file())


class _Names(NamedTuple):
    """The names in capitals that a tree uses, and the prefix that most of its settings carry
    (``.env.example``), empty when they share none. Only a name with that prefix is judged:
    ``OLLAMA_NUM_PARALLEL`` or ``NODE_ENV`` belongs to something else, and that the tree lacks
    it says nothing."""

    known: frozenset[str]
    prefix: str

    def invented(self, name: str) -> bool:
        return bool(self.prefix) and name.startswith(self.prefix) and name not in self.known


def _tracked_files(root: str) -> list[str]:
    """What git tracks under ``root``: no build output, no data, no private file. Where git
    does not answer (a container, a plain folder), every file."""
    try:
        listed = subprocess.run(
            ["git", "-C", root, "ls-files", "-z"], capture_output=True, check=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return sorted(_repo_index(root)[0])
    return [rel for rel in listed.stdout.decode("utf-8", errors="replace").split("\0") if rel]


@lru_cache(maxsize=32)
def _names_in(root: str) -> _Names:
    """Settings, constants and test names alike: every such word in the tree's text files.
    Only the words are kept, in memory (invariant 9), and a live ``.env`` is not opened."""
    from kbcore.config import Settings

    found: set[str] = set()
    settings: Counter[str] = Counter()
    for rel in _tracked_files(root):
        path = Path(root, rel)
        is_env = ".env" in path.name
        if is_env and not path.name.endswith((".example", ".sample", ".template")):
            continue
        try:
            if path.is_symlink() or path.stat().st_size > _MAX_FILE_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:1024]:
            continue
        names = set(_ENV_VAR.findall(data.decode("utf-8", errors="replace")))
        found |= names
        settings.update(name.split("_")[0] for name in names if is_env)
    word, times = (settings.most_common(1) or [("", 0)])[0]
    return _Names(
        known=frozenset(found | {name.upper() for name in Settings.model_fields} | set(os.environ)),
        prefix=f"{word}_" if times > settings.total() / 2 else "",
    )


def _candidates(text: str) -> list[str]:
    """Ordered, de-duplicated reference-shaped tokens found in ``text``."""
    out: list[str] = []
    for pattern in (_SOURCE_FILE, _REPO_PATH, _HOME_PATH, _ENV_VAR):
        for raw in pattern.findall(text):
            tok = raw.rstrip(_TRAILING)
            if tok and tok not in out:
                out.append(tok)
    return out


def _resolves(
    tok: str, root: str, rel: frozenset[str], names: frozenset[str], hooks: frozenset[str]
) -> bool:
    """True when a path-shaped token points at something that actually exists, or at a place
    outside the tree (``/etc/…``, another machine), of which the tree says nothing."""
    if tok.startswith("~/") and Path(tok).expanduser().exists():
        return True
    if tok.startswith("/") and not tok.startswith(f"{root}/"):
        return True
    cleaned = tok.lstrip("~").lstrip("/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned in rel or (Path(root) / cleaned).exists():
        return True
    if "/" in cleaned and any(r == cleaned or r.endswith("/" + cleaned) for r in rel):
        return True
    base = cleaned.rsplit("/", 1)[-1]
    return base in names or base in hooks


def _root_for_project(project: str | None) -> Path | None:
    """The tree a PROJECT's references should be resolved against, or None.

    References are only checkable against the repo the knowledge is about. This
    module resolved everything against the data-server tree, so a session about
    any OTHER project had every path-shaped token flagged: measured 2026-07-30,
    703 of 722 open `unresolved_refs` flags (97.4%) came from acme, h-redis,
    repeater and friends — files that could not possibly exist here. That noise
    buried the 19 real data-server flags and made the signal worthless.

    Returns None when no tree is known for the project. "I cannot see it" is not
    evidence that a reference is broken, so the caller must SKIP the check rather
    than flag — a false accusation is worse than a missed one for a signal whose
    only job is to draw an owner's attention.

    ``kb-system``, where knowledge about this server is filed (:mod:`kbcore.project_router`),
    has none either: its notes come from many machines, and name files of theirs.
    """
    if not project:
        return None
    from kbcore.config import settings

    for repo in settings.git_repos:
        if repo.name == project and repo.is_dir():
            return repo
    if project == _REPO_ROOT.name:
        return _REPO_ROOT
    return None


def unresolved_refs(
    text: str,
    *,
    project: str | None = None,
    repo_root: Path | str | None = None,
    hooks_dir: Path | str | None = None,
    limit: int = MAX_REFS,
) -> list[str]:
    """Reference-shaped tokens in ``text`` that resolve to NOTHING (flag only).

    Never mutates the text and never rejects the item — the caller stamps the
    result on ``meta.unresolved_refs`` and copies it into the review detail.
    Returns at most ``limit`` tokens, in first-appearance order. Files are judged only for a
    project whose tree is known, names in capitals also for ``kb-system``: our own prefix is
    ours wherever a note comes from.
    """
    tree = repo_root or (_root_for_project(project) if project is not None else _REPO_ROOT)
    names_tree = tree or (_REPO_ROOT if project == KB_TOOLING_PROJECT else None)
    if names_tree is None:
        return []
    hook_names = _hooks_index(str(hooks_dir or _HOOKS_DIR))
    names = _names_in(str(names_tree))

    out: list[str] = []
    for tok in _candidates(text):
        if _ENV_VAR.fullmatch(tok):
            if not names.invented(tok):
                continue
        elif tree is None or _resolves(tok, str(tree), *_repo_index(str(tree)), hook_names):
            continue
        out.append(tok)
        if len(out) >= limit:
            break
    return out
