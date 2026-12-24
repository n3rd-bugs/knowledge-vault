"""kbcli.repair lost-copies — bring back facts of which every copy was archived.

Thin shell over :mod:`kbcore.lost_copies`; no SQL (Invariant 2).
"""

from __future__ import annotations

from datetime import date

import typer

from kbcli.repair_shared import _clip, _fail, _flow, repair_app
from kbcore import lost_copies
from kbcore.errors import NotFound

_HEADER = (
    f"{'item':>8}  {'project':20}  {'type':9}  {'copies':>6}  {'left search':21}  "
    f"{'decision':38}  title"
)

_UNDO = """
undo / audit trail
  Each item is active again, still unverified, and its review row stays closed with a
  `restored` note. Nothing else changed.
    look at one  kb get <id>      replace it  kb supersede <id>""".strip()


def _table(rows: list[lost_copies.LostCopy], applied: bool) -> str:
    lines = [_HEADER, "-" * len(_HEADER)]
    for c in rows:
        if c.skip == lost_copies.ELSEWHERE:
            continue  # only counted: every search of the owner still finds the fact
        if c.skip:
            decision = f"stays: {c.skip}"
        elif c.restored:
            decision = "BACK"
        else:
            decision = "changed meanwhile, left alone" if applied else "would come back"
        lines.append(
            f"{'#' + str(c.item_id):>8}  {_clip(c.project, 20):20}  {c.type:9}  {c.copies:>6}  "
            f"{c.state + ' ' + str(c.left_on):21}  {_clip(decision, 38):38}  {_clip(c.title)}"
        )
    return "\n".join(lines)


def _tally(rows: list[lost_copies.LostCopy]) -> str:
    lost = [c for c in rows if c.skip is None]
    elsewhere = sum(1 for c in rows if c.skip == lost_copies.ELSEWHERE)
    text = (
        f"{len(lost)} fact(s) without a living copy, {sum(1 for c in lost if c.restored)} back, "
        f"{len(rows) - len(lost) - elsewhere} left out for the reason shown"
    )
    if elsewhere:
        text += (
            f"\n{elsewhere} more left one project only: {lost_copies.ELSEWHERE}, so your own "
            "searches find it, but a machine token of that project does not. Not changed here."
        )
    return text


@repair_app.command("lost-copies")
def repair_lost_copies(
    project: str | None = typer.Option(None, "--project", help="only this project"),
    left_on: str = typer.Option("", "--left-on", help="only items archived that day (YYYY-MM-DD)"),
    exclude: list[str] = typer.Option(
        [], "--exclude", help='leave these facts out, by the id of any copy, e.g. "12,34"'
    ),
    apply: bool = typer.Option(
        False, "--apply", help="bring them back (default: dry run, writes nothing)"
    ),
) -> None:
    """Bring back one copy of each fact whose copies were all archived as duplicates of each
    other. `kb review bulk --suggested-rejects --apply` did that until 2026-12-23. A copy that
    was archived for any other reason never comes back, nor does a fact that a link ties to
    another note: `kb trace ID` shows whether that one is a copy. Two copies that you rejected
    one by one look the same as that damage: --left-on narrows the list to its day, --exclude
    leaves single facts out. An id that no fact in the list has stops the command."""
    try:
        day = date.fromisoformat(left_on) if left_on else None
        without = {int(x) for given in exclude for x in given.split(",") if x.strip()}
    except ValueError as e:
        _fail(e)

    def _find() -> list[lost_copies.LostCopy]:
        found = [c for c in lost_copies.find(project) if day in (None, c.left_on)]
        if unknown := without - {i for c in found for i in c.members}:
            ids = ", ".join(f"#{i}" for i in sorted(unknown))
            raise NotFound(f"--exclude: no fact in the list has a copy {ids}; nothing was written")
        return [c for c in found if without.isdisjoint(c.members)]

    _flow(
        apply=apply,
        dry_fn=_find,
        apply_fn=lost_copies.restore,
        render=_table,
        tally=_tally,
        eligible_pred=lambda c: c.skip is None,
        empty="no fact lost a copy this way",
        dry_hint="dry run - nothing written. Re-run with --apply to bring them back.",
        none_hint="nothing to bring back.",
        prompt=lambda n: f"Bring back {n} fact(s), one copy each?",
        undo=_UNDO,
        hold_lock=True,
    )
