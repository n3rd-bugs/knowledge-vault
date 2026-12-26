"""kbmcp.setup_ways — the two ways in the kb_setup guide to get a machine to send.

One block with a one-time code (``with_code``), or the settings by hand (``by_hand``). The rest of
the guide is in ``kbmcp.tools_setup``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from textwrap import indent

from kbcore.config import settings

# How a machine gets the scripts; %s names the shell variable with its credential, which stays
# off curl's command line. No block here has a comment: the shell of a Mac (zsh) takes a pasted `#`
# for a command and `~15` for a folder, and of a block with "# ... expires in ~15 min" it ran
# nothing at all.
_THERE = "mkdir -p ~/.claude/kb-setup && cd ~/.claude/kb-setup &&\n"
_FILE_LOOP = """for f in install.sh flush-session-to-kb.sh kb-session-brief.sh \\
         kb-mcp-call.sh notify-complete.sh turn-start.sh \\
         kb-hook-dispatch.sh kb-flush-backfill.sh update.sh kb-mail.sh kb-selftest.sh; do"""
_FETCH = f"""({_FILE_LOOP}
  printf 'ipv4\\nheader = "Authorization: Bearer %%s"\\n' "$%s" |
    curl -fsS -K - "$KB_REST_URL/api/setup/$f" -o "$f" || exit 1
  [ -s "$f" ] || exit 1
done) &&
"""
# The cached set can repair update.sh itself when the other hooks match.
_INSTALL = f"""if [ -e ~/.claude/kb-trust/allowed_signers ]; then (
  for i in 1 2 3 4 5 6; do [ ! -e .update.lock ] || sleep 10; done
  if [ -e .update.lock ]; then
    echo 'Please try this block again in a few minutes when the update has finished.' >&2
    exit 1
  fi
  kb_setup_ready() (
{indent(_FILE_LOOP, "    ")}
      [ -s "$f" ] || exit 1
      case "$f" in install.sh|kb-selftest.sh|update.sh) continue ;; esac
      cmp -s "$f" ~/.claude/hooks/"$f" || exit 1
    done
  )
  if ! kb_setup_ready; then
    bash ~/.claude/hooks/update.sh || exit 1
    kb_setup_ready || exit 1
  fi
  KB_SETUP_MANIFEST_FILE=/dev/null bash ~/.claude/kb-setup/install.sh
)
else
{indent(_FETCH % "KB_ENROL_CODE", "  ")}  bash ~/.claude/kb-setup/install.sh
fi"""
# MCP lives on its own host (kb.<domain>), not under the REST base.
_PLACEHOLDER_MCP_URL = "https://kb.example.com/mcp"


def with_code(url: str, enrol: object) -> str:
    """The one block for a machine. The code is what travels through the transcript, NOT the
    credential: once the machine has redeemed it, what the session hooks send into the KB and its
    backups is a dead string."""
    mins = max(1, round((enrol.expires_at - datetime.now(UTC)).total_seconds() / 60))
    auth = (
        f"a narrow, revocable credential for project '{enrol.project}'"
        if enrol.grants_owner
        else "a credential for THIS MACHINE carrying exactly your own grants, revocable on its own"
    )
    return f"""
## Set this machine up (one block, nothing to copy by hand)

The code in it works once, for about {mins} minutes.

```bash
export KB_REST_URL={url}
export KB_ENROL_CODE={enrol.code}
{_THERE}{_INSTALL} && {{
  ~/.claude/hooks/kb-flush-backfill.sh &&
  ~/.claude/hooks/kb-flush-backfill.sh --push
}}
```

That fetches the hooks, redeems the code for {auth}, and registers the hooks. The last two
commands show what this machine never captured, and send it. The project is
**`{enrol.project}`**: the hooks file a folder under its name in lower case, with `-` for whatever
is no letter or digit. The installer's `config:` line says how this machine sends.

**For each further project** run the block of a new `kb_setup(project=...)`: on a machine that knows
this KB's key (`~/.claude/kb-trust`) it adds that project's token and leaves the rest alone. Such a
machine takes signed scripts only. The block waits up to a minute for an update, then asks you
to try again if it is still running. The set in `~/.claude/kb-setup` can repair `update.sh` itself.
If the set is incomplete or the other hooks differ, the block gets the newest signed release first.
A machine with older hooks gets the current scripts and the key as well. `export KB_MACHINE=<name>`
first if another machine has the same host name (Git Bash and WSL on one PC, cloned VMs).

If no token was added, the installer's last lines say why (exit code 3). Ask for a new code rather
than reusing this message.
"""


def by_hand(url: str, configured: bool, token: str | None, why: str, inline: bool) -> str:
    """The four ways that a machine can send, for one that has no code."""
    # MCP is a DIFFERENT service on a DIFFERENT host from REST — kbrest serves only /api/* and has
    # no /mcp route at all, so deriving the MCP endpoint by appending "/mcp" to the REST base hands
    # out a URL that cannot work. The MCP base is kb_public_url (what the server advertises for
    # OAuth metadata). It is not set on every deployment path, so fall back to a labelled
    # placeholder rather than inventing one.
    mcp_base = (settings.kb_public_url or "").strip().rstrip("/")
    mcp_url = f"{mcp_base}/mcp" if mcp_base else _PLACEHOLDER_MCP_URL
    if token:
        remote_hint = (
            "Your bearer is filled in (you authenticated this call with that same token, so this "
            "discloses nothing new). Do not echo it elsewhere."
        )
    elif configured:
        remote_hint = (
            "Your KB's REST address is filled in, you only need to add `KB_TOKEN`: this machine's "
            "OWN token, which a one-time code gets. No token is embedded here: the master token "
            "works only on the KB server itself, and a Google sign-in carries no token to copy."
        )
    else:
        remote_hint = (
            "Set `KB_REST_URL` to your KB's REST base (e.g. `https://api.<your-host>`) and "
            "`KB_TOKEN` to this machine's token."
        )
    mcp_hint = (
        ""
        if mcp_base
        else " (This server does not publish its MCP address: the one here is a placeholder. Yours "
        "is what you gave `claude mcp add`, ending in `/mcp`.)"
    )
    token_line = token or "<your KB bearer token>"
    no_block = f"\nOne-command setup is not available here: {why}\n" if why else ""
    scripts = (
        "Write the files below to `~/.claude/kb-setup/`, then run the installer."
        if inline
        else "Get the scripts with the token (`KB_TOKEN` in that file), then run the installer. In "
        "LOCAL mode they are in the repository, and a machine without a token gets them from "
        "`kb_setup(include_scripts=true)`."
    )
    fetch = (
        ""
        if inline
        else (
            f"export KB_REST_URL={url}\n. ~/.claude/kb-flush.env &&\n{_THERE}" + _FETCH % "KB_TOKEN"
        )
    )
    return f"""
## By hand

If `~/.claude/kb-trust/allowed_signers` exists, run `bash ~/.claude/hooks/update.sh` and stop
there, even if it fails. The rest is for a machine without the key.
{no_block}
Without `~/.claude/kb-flush.env` the installer picks the way that this machine sends, and the first
match wins:

1. **LOCAL mode**: this is the KB's own server, with the repository in `$KB_DIR` (default
   `~/kb/repo`, then `~/data-server`) and `uv` on `PATH`. No token.
2. **MCP mode**, zero config: `~/.claude.json` has a server whose name matches `kb` or `knowledge`,
   with a bearer and an address that ends in `/mcp`. The hooks call `kb_ingest_session` and
   `kb_search` there.
3. **CONNECTOR mode**, zero config: there is a `claude` binary, for a machine with the claude.ai
   OAuth connector only. The hooks go through `claude -p`: each 24 KB spends Claude usage, and of
   more than 2 MB at once only the newest part is sent.
4. **REMOTE mode**: the KB's REST address with a token.

**CONNECTOR outranks REMOTE**, and nearly every machine with Claude Code has a `claude` binary. The
installer never changes a `~/.claude/kb-flush.env` that exists. So for a mode of your choice write
that file first and `chmod 600` it:

**REMOTE.** {remote_hint}
```
KB_REST_URL={url}
KB_TOKEN={token_line}
```

**MCP**, only where the KB takes a bearer over MCP: on its server, or through an SSH tunnel to it.
Its public MCP address takes Google sign-in only.{mcp_hint}
```
KB_MCP_URL={mcp_url}
KB_TOKEN={token_line}
```

**CONNECTOR**, no token at all:
```
KB_CONNECTOR=1
CLAUDE_BIN=/absolute/path/to/claude
```

**LOCAL:**
```
KB_DIR=/absolute/path/to/the/kb/repo
UV=/absolute/path/to/uv
```

{scripts}

```bash
if [ -e ~/.claude/kb-trust/allowed_signers ]; then
  bash ~/.claude/hooks/update.sh
else
{indent(fetch, "  ")}  bash ~/.claude/kb-setup/install.sh
fi
```

It needs no sudo, can be run again at any time, and leaves your other hooks alone.
"""
