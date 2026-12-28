"""kbmcp.tools_batches — "do the triage" in a chat: machine notes for its model to judge (§7.4).

The same functions as ``kb review batch`` and ``kb review verdicts``, for claude.ai, the phone and
sessions on other machines, which have no command line of the KB. Owner only. The chat reads the
text itself, so it gets less of it at a time than the sub-agent on the server.
"""

from __future__ import annotations

import logging

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError

from kbcore import review_answer, review_batch, review_batch_report, review_verdicts, scope
from kbcore.errors import KBError, client_text
from kbmcp import ANNOTATIONS_WRITE

log = logging.getLogger("kbmcp")

USUAL, MOST = 60, 100


def _client(ctx: Context) -> str:
    """The name that the client gave at the handshake."""
    params = ctx.session.client_params
    return params.clientInfo.name if params else ""


def _reader(client: str) -> str:
    """Who sees what a tool returns. Claude may see every project. What any other client reads
    goes to another company, so it gets no more than Codex may see."""
    claude = any(word in client.lower() for word in ("claude", "anthropic"))
    return review_batch.CLAUDE if claude else review_batch.CODEX


def _refusal(tool: str, client: str, err: KBError) -> ToolError:
    log.info("%s refused for the client %r: %s", tool, client, err)
    if _reader(client) == review_batch.CLAUDE:
        return ToolError(client_text(err))
    return ToolError(
        f"{client_text(err)} (This client calls itself {client!r}. Only Claude may see every "
        "project, any other client those for Codex.)"
    )


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=ANNOTATIONS_WRITE)
    def kb_review_batch(
        ctx: Context, n: int = USUAL, project: str | None = None, order: str = "shown"
    ) -> str:
        """Get the next machine notes to judge ("do the triage"), those first that sessions are
        shown most. The text says how to judge them and what an answer looks like. Judge every
        number yourself, then hand in the answer with kb_review_verdicts. This changes no note,
        and the same notes are not handed out again for a day. Notes that contradict each other
        are only settled on the server.

        n is at most 100. order is 'shown', 'newest' or 'oldest'; project narrows the choice."""
        client = _client(ctx)
        try:
            scope.require_owner("kb_review_batch")
            batch = review_batch.open_batch(min(n, MOST), project, order, _reader(client))
        except KBError as e:
            raise _refusal("kb_review_batch", client, e) from e
        return batch.text if batch else review_batch_report.nothing(project, _reader(client))

    @mcp.tool(annotations=ANNOTATIONS_WRITE)
    def kb_review_verdicts(
        ctx: Context, answer: str, by: str, apply: bool = False, check: str | None = None
    ) -> str:
        """Hand in the verdicts on a batch of kb_review_batch: the line with its code, then one
        line for every number. by is the name of the model that judged, for example 'sonnet'.

        Without apply nothing changes, and the reply says what would happen. Show the user that,
        and after their yes send the same answer and model name with apply=true and check
        set to the word from the preview. Only the user confirms a note. The reply names
        the command that takes the batch back."""
        client = _client(ctx)
        try:
            scope.require_owner("kb_review_verdicts")
            said = review_answer.check(answer, reader=_reader(client))
            todo = review_verdicts.plan(said, by)
            if not apply:
                again = f"Send the same answer with apply=true, check='{todo.check}'."
                return f"{review_batch_report.preview(todo)}\n{again}"
            if check != todo.check:
                raise ToolError(review_verdicts.CHECK_FIRST)
            return review_batch_report.result(todo.code, review_verdicts.apply(todo))
        except KBError as e:
            raise _refusal("kb_review_verdicts", client, e) from e
