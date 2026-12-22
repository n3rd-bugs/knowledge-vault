"""kbcli.repair lost-copies — bring back facts of which every copy was archived.

Thin shell over :mod:`kbcore.lost_copies`; no SQL (Invariant 2).
"""

from __future__ import annotations

import typer

from kbcli.repair_shared import _clip, _flow, repair_app
from kbcore import lost_copies

_HEADER = f"{'item':>8}  {'project':20}  {'type':9}  {'copies':>6}  {'decision':34}  title"

_UNDO = """
undo / audit trail
  Each item is active again, still unverified, and its review row stays closed with a
  `restored` note. Nothing else changed.
    look at one  kb get <id>      replace it  kb supersede <id>""".strip()


def _table(rows: list[lost_copies.LostCopy], applied: bool) -> str:
    lines = [_HEADER, "-" * len(_HEADER)]
    for c in rows:
        if c.skip:
            decision = f"stays: {c.skip}"
        elif c.restored:
            decision = "BACK"
        else:
            decision = "changed meanwhile, left alone" if applied else "would come back"
        lines.append(
            f"{'#' + str(c.item_id):>8}  {_clip(c.project, 20):20}  {c.type:9}  {c.copies:>6}  "
            f"{_clip(decision, 34):34}  {_clip(c.title)}"
        )
    return "\n".join(lines)


def _tally(rows: list[lost_copies.LostCopy]) -> str:
    skipped = sum(1 for c in rows if c.skip)
    back = sum(1 for c in rows if c.restored)
    return f"{len(rows) - skipped} fact(s) without a living copy, {back} back, {skipped} left out"


@repair_app.command("lost-copies")
def repair_lost_copies(
    project: str | None = typer.Option(None, "--project", help="only this project"),
    apply: bool = typer.Option(
        False, "--apply", help="bring them back (default: dry run, writes nothing)"
    ),
) -> None:
    """Bring back one copy of each fact whose copies were all archived as duplicates of each
    other. `kb review bulk --suggested-rejects --apply` did that until 2026-12-23."""
    _flow(
        apply=apply,
        dry_fn=lambda: lost_copies.find(project),
        apply_fn=lost_copies.restore,
        render=_table,
        tally=_tally,
        eligible_pred=lambda c: c.skip is None,
        empty="no fact lost all its copies",
        dry_hint="dry run - nothing written. Re-run with --apply to bring them back.",
        none_hint="nothing to bring back.",
        prompt=lambda n: f"Bring back {n} fact(s), one copy each?",
        undo=_UNDO,
        hold_lock=True,
    )
