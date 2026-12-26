"""kbcore.save_request — after a compaction a session is asked to save what will last.

Right after it a session still knows the best of what it found out, and soon it will not. The
owner names the projects in ``KB_SAVE_REQUEST_PROJECTS``; as long as that is empty, nothing here
does anything.

The start hook reports the compaction and asks for the start text at the same time. If the
report comes second, this request is lost.

All of it is in memory only: after a restart of the server a session may be asked once more.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict

from kbcore import scope, tool_calls
from kbcore.config import settings

#: The two calls of one start arrive close together.
SOON_SECONDS = 15
#: A long session is compacted again and again.
AGAIN_SECONDS = 6 * 3600
MAX_SESSIONS = 2_000
#: Stands before the project in the numbers of ``kb tools``.
COUNTED = "save_request:"
_LINES = (
    "[KB] This session was just compacted. Before you go on, save up to three things from it that "
    "will still matter in a month and that you have not saved yet: a decision with its reason, a "
    "trap, the cause of a bug with its fix.\n"
    "One kb_save each, with your project; kb_supersede where an older note is wrong now. If "
    "nothing will last, save nothing."
)

_Who = tuple[str, str, str]  # the name of the token, the project, the session


class _Sessions:
    """Those that were compacted just now, and those that were asked lately."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._compacted: OrderedDict[_Who, float] = OrderedDict()  # and not asked yet
        self._asked: OrderedDict[_Who, float] = OrderedDict()

    def compacted(self, who: _Who) -> None:
        with self._lock:
            _forget(self._asked, AGAIN_SECONDS)
            if who not in self._asked:
                self._compacted[who] = time.monotonic()
                self._compacted.move_to_end(who)
                _forget(self._compacted, SOON_SECONDS)

    def ask(self, caller: tuple[str, str], session: str | None) -> bool:
        with self._lock:
            _forget(self._compacted, SOON_SECONDS)
            if session is None:  # Older hooks name only the project.
                who = next((one for one in self._compacted if one[:2] == caller), None)
            else:
                who = (*caller, session)
            if who is None or who not in self._compacted:
                return False
            self._asked[who] = self._compacted.pop(who)
            _forget(self._asked, AGAIN_SECONDS)
            return True


def _forget(times: OrderedDict[_Who, float], seconds: float) -> None:
    """Drop what is older than that, and the oldest where there are too many."""
    since = time.monotonic() - seconds
    while times and (len(times) > MAX_SESSIONS or next(iter(times.values())) < since):
        times.popitem(last=False)


_sessions = _Sessions()


def compacted(project: str, session: str) -> None:
    """This ``session`` of ``project`` has just lost its context. Who may not write there is not
    asked to, and so learns nothing about the setting either."""
    who, name = scope.current(), project.lower()
    if name in settings.save_request_projects and (who.is_owner or project in who.write_projects):
        _sessions.compacted((who.name, name, session))


def lines(project: str, session: str | None = None, source: str = "") -> str:
    """The request, if the start text is for a session that was compacted just now."""
    if session is not None and source != "compact":
        return ""
    if not _sessions.ask((scope.current().name, project.lower()), session):
        return ""
    tool_calls.note(f"{COUNTED}{project.lower()}", failed=False)
    return _LINES
