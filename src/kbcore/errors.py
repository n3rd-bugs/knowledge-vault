"""kbcore.errors — domain exceptions (CLAUDE.md §Code style).

kbcore raises these; the MCP layer converts them to clean tool errors and the
CLI to exit messages. Never let raw psycopg errors cross the service boundary.
"""

from __future__ import annotations


class KBError(Exception):
    """Base class for all Knowledge Vault domain errors."""


class NotFound(KBError):
    """Referenced item/entity does not exist."""


class DuplicateContent(KBError):
    """Ingest was a content-hash duplicate and no new item was created."""


class InvalidOperation(KBError):
    """Operation violates an invariant (e.g. superseding an already-superseded item)."""


class AlreadySuperseded(InvalidOperation):
    """The OLD item is already superseded — a second resolver's request is moot.

    A narrower InvalidOperation so an automated caller (the nightly evidence
    step, journald 2026-09-13 05:54:20) can treat exactly this case as "already
    done" while every OTHER invariant violation (self-supersession, a dead
    replacement, an inverted interval) still surfaces as the error it is.
    """


class LockLost(KBError):
    """A held advisory lock went to another session after its connection dropped (KB 61595)."""


class EmbedderUnavailable(KBError):
    """The Ollama embedding endpoint could not be reached or returned an error."""


class DatabaseUnavailable(KBError):
    """Postgres could not be reached (refused, restarting, connection dropped).

    Raised only inside :func:`kbcore.db.fail_fast` — the request-path credential
    lookups, which must fail at once instead of waiting out the connect-retry
    budget. Retryable: the surfaces answer it with a 503, never a 401 (a down
    database is not a bad credential).
    """


class ExtractorUnavailable(KBError):
    """The Ollama extractor (/api/chat) could not be reached (connectivity blip).

    Reserved for TRANSIENT availability failures — connect errors, a model that is
    not pulled/loaded, a 5xx server hiccup. The queue drain DEFERS these (row stays
    'pending', attempts unchanged) so the next run retries once Ollama is back.
    """


class ExtractionFailed(KBError):
    """The extractor ran but the FAILURE is deterministic in this row's content.

    Unparseable / unterminated-<think> output, an HTTP 4xx shaped by the request,
    or a per-row read timeout on the long budget — re-running the 14B on the same
    text will fail identically. The queue drain marks these 'failed' (incrementing
    attempts) so the attempts cap bounds a poison row instead of retrying forever.
    """


class UnusableReply(ExtractionFailed):
    """The model did answer, and nothing can be made of the answer: it fell into a loop until
    the context was full, or gave no JSON. So it is alive, and the same text gets the same reply
    tomorrow. A timeout is no such case: then something else may have had the card.
    """


#: The errors that mean "a model did not do its part". Their text names hosts and models of this
#: server, and may quote what a model said.
MODEL_ERRORS = (EmbedderUnavailable, ExtractorUnavailable, ExtractionFailed)
MODEL_ERROR_TEXT = (
    "the KB could not do this: a model it needs gave no usable answer; "
    "try again in a few minutes (the server's log has the details)"
)


def client_text(err: Exception) -> str:
    """What a client may read of ``err``. Whoever answers with it logs the error itself."""
    return MODEL_ERROR_TEXT if isinstance(err, MODEL_ERRORS) else str(err)
