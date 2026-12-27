"""kbcli.batch_files — where the texts and the answers of review batches lie (§7.4).

They hold notes of every project, so nobody else may read the folder, and they go after a week.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import typer

from kbcore import review_batch, review_batch_text
from kbcore.config import settings
from kbcore.errors import InvalidOperation

#: Codex sets these for the commands that it runs. What is read there goes to OpenAI, so then a
#: text and a dry run show only the projects that Codex may see, whatever --for says.
_INSIDE_CODEX = ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED")
#: What the last preview of all batches showed (kbcli.batch_all_cmds).
SHOWN = "all.shown.txt"
_OWN_FILE = re.compile(rf"[0-9a-f]{{6}}(\.answer|\.refused)?\.txt|{re.escape(SHOWN)}")


def reader(asked: str | None = None) -> str:
    """Who judges, or reads what is printed: Codex inside Codex, else whom ``--for`` names."""
    if any(os.environ.get(name) for name in _INSIDE_CODEX):
        return review_batch.CODEX
    return asked or review_batch.CLAUDE


def folder() -> Path:
    found = settings.kb_state_dir.expanduser() / "triage"
    found.mkdir(parents=True, exist_ok=True)
    found.chmod(0o700)
    oldest = time.time() - review_batch.LIFETIME.total_seconds()
    for path in found.iterdir():
        if _OWN_FILE.fullmatch(path.name) and path.stat().st_mtime < oldest:
            path.unlink(missing_ok=True)
    return found


def paths(where: Path, code: str) -> tuple[Path, Path, Path]:
    """The text, its answer, and an answer that was refused."""
    return tuple(where / f"{code}{kind}.txt" for kind in ("", ".answer", ".refused"))


def write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)


def answer_if_any(where: Path, code: str) -> str | None:
    """None while there is no answer. A judge that was stopped can leave an empty file."""
    path = paths(where, code)[1]
    text = path.read_text("utf-8", errors="replace") if path.is_file() else ""
    return text if text.strip() else None


def answer_of(where: Path, code: str) -> str:
    text = answer_if_any(where, code)
    if text is None:
        path = paths(where, code)[1]
        raise InvalidOperation(f"batch {code} has no answer yet, it belongs into {path}")
    return text


def set_aside(where: Path, code: str) -> None:
    """A refused answer makes room for the next: the text can be judged again."""
    answer_of(where, code)
    _text, answer, refused = paths(where, code)
    answer.replace(refused)


def renew(where: Path, code: str) -> None:
    """A batch that was left keeps its notes for another day, and its files for another week."""
    review_batch.hand_out_again(code)
    text, answer, _refused = paths(where, code)
    if answer.is_file():
        answer.touch()
    if text.is_file():
        write_private(text, review_batch_text.of_today(text.read_text("utf-8")))


def clear(where: Path, code: str) -> None:
    """What is left of a batch that was carried out."""
    for path in paths(where, code):
        path.unlink(missing_ok=True)


def show(where: Path, code: str, who: str, judged: bool = False) -> None:
    """What the judge of a batch needs: the text, the place for the answer, and for Codex the
    command that starts it."""
    text, answer, _refused = paths(where, code)
    if not judged:
        typer.echo(f"text: {text}")
    typer.echo(f"answer: {answer}")
    if who == review_batch.CODEX and not judged:
        # What the notes say could talk this Codex into something, and in the folder above lie the
        # texts of other projects: it works in an empty one, without a shell and the user's apps.
        empty = where / "empty"
        empty.mkdir(exist_ok=True)
        typer.echo(
            "judge: codex exec --ephemeral --ignore-user-config --skip-git-repo-check "
            "--disable shell_tool --disable apps --sandbox read-only "
            f"-C {empty} -o {answer} - < {text}"
        )
