"""kbmcp.tools_setup — the kb_setup MCP tool: install the KB Claude Code hooks.

A server-side tool can't touch the CALLING machine's ``~/.claude``; instead it
returns a guide that a Claude Code client there can follow by itself. The hook
scripts ship as package data under ``setup_assets/`` (same pattern as
kbweb/static) so this works from the container, where ``contrib/`` is absent.
A drift-guard test keeps the shipped copies identical to ``contrib/``.
"""

from __future__ import annotations

import logging
import secrets
from pathlib import Path

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_http_headers

from kbcore import enrolment, scope, setup_url
from kbcore.config import settings
from kbcore.errors import KBError
from kbmcp import ANNOTATIONS_WRITE, setup_ways

log = logging.getLogger("kbmcp.setup")

ASSETS_DIR = Path(__file__).parent / "setup_assets"
_SCRIPTS = (
    "flush-session-to-kb.sh",
    "kb-session-brief.sh",
    "kb-mcp-call.sh",
    # The dispatcher is the ONLY thing install.sh registers with Claude Code, so
    # the air-gapped embed is incomplete without it (a box would end up with five
    # registered hooks pointing at a file it was never given). It is ~100 lines.
    "kb-hook-dispatch.sh",
    "install.sh",
)
_NO_PROJECT = (
    "an enrolment code must name the project this machine will capture. Ask again as "
    '`kb_setup(project="<project>")` (usually the repo you are in), and this section '
    "becomes a single copy-paste block."
)
_PLACEHOLDER_URL = "https://api.example.com"


def _read(name: str) -> str:
    return (ASSETS_DIR / name).read_text()


def _presented_bearer_token() -> str | None:
    """The caller's OWN machine token presented on THIS request, or None.

    - **OAuth identity** (Google) → None: echoing a bearer would ESCALATE it (the
      pre-fix bug handed such callers the MASTER key).
    - **The master token** → None: it works only on the KB server itself (the tunnel
      refuses it), and the guide is for ANOTHER machine, which enrols for its own.
    - **A ``kbg_`` grantee** on the local bearer surface → its OWN token: nothing new.
    """
    try:
        tok = get_access_token()
    except Exception:  # outside a request context (tests calling directly)
        tok = None
    if tok is not None:
        return None
    header = get_http_headers().get("authorization", "")
    presented = header[7:].strip() if header[:7].lower() == "bearer " else ""
    if not presented or secrets.compare_digest(presented.encode(), settings.kb_token.encode()):
        return None
    return presented


def build_setup_guide(
    rest_url: str | None = None,
    token: str | None = None,
    enrol: object | None = None,
    include_scripts: bool = False,
    no_code: str = "",
) -> str:
    """The set-up guide as text. ``no_code`` says why there is no enrolment code.

    ``KB_REST_URL`` in it is (in order) the ``rest_url`` argument, the server's configured
    ``kb_public_rest_url``, else a generic placeholder. ``token`` is the caller's OWN presented
    bearer (see ``_presented_bearer_token``): a grantee's kbg_ token, and None for the owner and
    for OAuth-authed callers, who are told why instead.
    """
    # rest_url is a fetch-and-execute target (curl|bash at install time), so it is
    # validated + host-gated in the kbcore chokepoint, never merely .strip()'d here.
    configured = setup_url.rest_url_to_render(rest_url)
    url = configured or _PLACEHOLDER_URL
    # A code with no project cannot be redeemed, so a block for one would advertise a command that
    # always fails (KB 1198).
    with_code = enrol is not None and bool(getattr(enrol, "project", None))
    ways = setup_ways.with_code(url, enrol) if with_code else ""
    if not with_code or include_scripts:
        why = "" if with_code else no_code or _NO_PROJECT
        ways += setup_ways.by_hand(url, bool(configured), token, why, include_scripts)
    if include_scripts:
        ways += "\n## The files (verbatim)\n\n" + "\n\n".join(
            f"### File: `~/.claude/kb-setup/{name}`\n\n```bash\n{_read(name).rstrip()}\n```"
            for name in _SCRIPTS
        )
    else:
        ways += f"""
The scripts are at `GET {url}/api/setup/<name>` and in the KB's repository, in
`contrib/claude/kb-session-flush/`. They are not in this reply, because nobody reads them here and
they would fill your context. `kb_setup(include_scripts=true)` puts them in, for a machine that
cannot reach the KB over HTTP.
"""
    return f"""# Install the KB Claude Code session hooks (on THIS machine)

They connect this machine's Claude Code sessions to the Knowledge Vault. `install.sh` registers one
script (`kb-hook-dispatch.sh`) for six events, and it calls the others:

- **Flush out** (`PreCompact`, `SessionEnd`, `Stop`; `flush-session-to-kb.sh`): the new text of a
  session goes to the KB before a compaction and at the end, and during a long session also after a
  reply, once 4 MB are new or 64 KB have waited for half an hour. It is the whole transcript, with
  the output of tools. The KB takes out credentials in the forms that it knows before it stores it.
- **Pre-brief in** (`SessionStart`; `kb-session-brief.sh`): a new session starts with notes from the
  KB that fit the repository's latest commits. Every session, also a resumed or compacted one, gets
  a note about its session mail (`KB_MAIL_NOTE=0` turns that off).
- **Per-prompt recall** (`UserPromptSubmit`): notes that fit the prompt, as
  `[KB recall · project …]`. `KB_PROMPT_RECALL=0` in `~/.claude/kb-flush.env` turns it off.
- **On the phone** (`Stop`; `PreToolUse` only for the two tools that open a dialog): that Claude has
  finished, or waits for an answer, if `~/.claude/notify.env` names a channel.
- **Updates**: the machine installs new releases of these scripts by itself, a week after they came
  out, if the KB's server has signed them (`KB_HOOK_AUTO_UPDATE=0` turns that off).
{ways}
## Check it

Run the smoke test that the installer prints, then look at `~/.claude/hooks/flush-session.log`:

| Mode (the installer's `config:` line) | Success line |
|------|--------------|
| LOCAL | `local <project> ok bytes=N (offset N/N)` |
| MCP **or** REMOTE | `flush <project> ok bytes=N (offset X/Y)` |
| CONNECTOR | `connector <project> ok bytes=N (offset X/Y)` |

`partial … — will resume` means that the rest goes with the next firing. New sessions then start
with a `[KB pre-brief · project …]` block.

## Which project a session files under

The **git root's** directory name, slugified: a session in a subdirectory files under the repo. To
name a workspace explicitly, put one line in `.kbproject` at the repo root (e.g. `wonka`), or
without git in the folder or one above it. Each project needs its own token (`kb_setup(project=...)`
again), and the hooks say `NEEDS TOKEN` with the project's name when one is missing.

## If it does not work

The hooks always exit 0, so that they never block Claude Code. **The log is the only place where a
problem shows up**; the next session is told about it:

- `NOT CONFIGURED: no transport in …`: no mode is set, and the session was **not** captured.
- `NOT CONFIGURED: no JSON tool …`: neither jq nor python3 was found. Put a static `jq` into
  `~/.claude/hooks/`, or set `KB_JQ=/path/to/jq` in `~/.claude/kb-flush.env`. No sudo is needed.
- `NEEDS TOKEN: …`: the project has no token, or a refused one (401). The line has the call to make.
- `chunk FAILED (<code>: …)`: refused, in the KB's own words; `(000)`: not reached at all. In
  CONNECTOR mode: the KB connector is not enabled in the claude.ai account.
- `NOT CAPTURED <n> bytes`: too large for CONNECTOR mode, and dropped. The line names the
  transcript; send it again over REST.
- Nothing at all: the hooks are not registered. Run the installer again.

A piece that failed is sent again with the next firing, from exactly where it stopped.

To stop the hooks, move their settings away: `mv ~/.claude/kb-flush.env ~/.claude/kb-flush.env.off`.
From then on they send nothing and ask for nothing, in open sessions and by the timer too. Once the
file is back, the text from in between is sent. The KB's tools stay on: switch them off in `/mcp`.
"""


def _consolidation_status_line() -> str:
    from kbcore import jobs

    st = jobs.latest_consolidation_status()
    if not st:
        return "no runs recorded yet"
    tail = f" — {st['result']}" if st.get("result") else ""
    return f"latest run #{st['id']} ({st['requested_by']}): {st['status']}{tail}"


def register(mcp) -> None:
    """Register the control-plane tools (kb_setup, kb_consolidate)."""

    @mcp.tool(annotations=ANNOTATIONS_WRITE)
    def kb_consolidate() -> str:
        """Request an on-demand nightly consolidation run (dedupe, summaries,
        contradiction detection + evidence + auto-resolution, archive, re-embed).

        The run executes on the host worker (GPU) and takes from minutes to hours;
        this only enqueues it and returns at once. Call it ONCE: while a run waits or
        works, a second call changes nothing, but after its end it starts another one.
        kb_stats says when the last run ended ("last consolidation").
        """
        from kbcore import jobs

        # Owner-only (v1): consolidation spans the WHOLE KB and spends the owner's
        # GPU/14B (Invariant 8) — a grantee cannot trigger it.
        scope.require_owner("kb_consolidate")
        req_id, created = jobs.request_consolidation("mcp")
        head = (
            f"queued consolidation request #{req_id}"
            if created
            else f"a run is already in progress (request #{req_id})"
        ) + "; kb_stats says when it has ended (a second call here may start another run)"
        return f"{head}\n{_consolidation_status_line()}"

    # NOT read-only: kb_setup mints an enrolment code and can return a grantee's own
    # bearer (never the master), so it keeps full approval friction (a lighter,
    # read-only badge would let a prompt-injected session pull either silently).
    @mcp.tool(annotations=ANNOTATIONS_WRITE)
    def kb_setup(
        rest_url: str | None = None,
        project: str | None = None,
        include_scripts: bool = False,
    ) -> str:
        """Set up the KB Claude Code session hooks on the machine running this
        client. Returns a guide with one block to run there. The hooks send the
        text of each session to the KB while it runs and at its end, and bring
        notes from the KB into new sessions and prompts. rest_url is only needed
        when the KB does not know its own REST address (e.g.
        https://api.your-host).

        Setup is one command: the guide carries a ONE-TIME ENROLMENT CODE that
        the installer exchanges for this machine's own credential, so no bearer
        is ever pasted by hand. The code is single-use and expires in minutes —
        it is safe to emit into a conversation precisely because it stops being
        a credential the moment it is used. A caller with no access to enrol
        anything gets the manual guide instead. A caller's own kbg_ token is
        embedded directly; the master token never is (it works only on the server).

        Pass `project` to scope the credential (usually the repo you are in; my_repo
        becomes my-repo, as the hooks spell it). The machine gets a NARROW, revocable
        token for it, never the master key. For a further project call this again: on
        a machine that is set up the block only adds that project's token.

        The reply does NOT include the hook scripts: they are ~23k tokens that
        get written to disk and executed verbatim, and the bootstrap command
        fetches them. Pass include_scripts=true only for a machine that cannot
        reach the KB over HTTP.
        """
        # VALIDATE BEFORE MINTING. rest_url is a fetch-and-execute target, and build_setup_guide
        # used to be the first thing to reject a bad one — AFTER a single-use enrolment code had
        # been issued and burnt. Five burns disable the issuer, so a fat-fingered URL could lock
        # enrolment out; the kbcore chokepoint is asked first and writes nothing.
        try:
            setup_url.rest_url_to_render(rest_url)
        except KBError as e:
            raise ToolError(str(e)) from e
        # An enrolment code for any caller that HAS authority to enrol something. Safe to emit
        # unprompted: single use, minutes long. Without grants: no code, and the manual guide.
        issued, no_code = None, ""
        try:
            issued = enrolment.create_code(note="kb_setup", project=project)
        except KBError as exc:
            no_code = str(exc)
            log.info("no enrolment code issued: %s", exc)
        except Exception:  # noqa: BLE001 — enrolment must never break setup
            no_code = "the KB could not make a code just now. Try again in a minute."
            log.warning("enrolment code issue failed; returning the manual guide", exc_info=True)
        try:
            return build_setup_guide(
                rest_url,
                token=_presented_bearer_token(),
                enrol=issued,
                include_scripts=include_scripts,
                no_code=no_code,
            )
        except OSError as e:  # packaged assets unreadable — surface cleanly
            log.exception("kb_setup asset read failed")
            raise ToolError(f"setup assets unavailable: {e}") from e
        except KBError as e:  # e.g. an invalid rest_url (a fetch-and-execute target)
            raise ToolError(str(e)) from e
