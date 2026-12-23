# Future plans

What is not built yet, and what would start it. Nothing here is in progress. An entry leaves this page when it is
built or dropped; finished work is in the git history.

| Plan | What it gives | Starts when |
|---|---|---|
| **Repositories of one client read each other** | The groups and `kb project group` are built (PLAN.md §10). Still to come: the owner switches the groups on one at a time, then a search over a whole group on request, and links between near-identical notes of one client | Every machine runs the new hooks, and `.env` is in an encrypted backup |
| **A page that shows who wrote what** | One page with everything a person or machine other than the owner saved or replaced. The access log already records it, but nothing shows it | **Before** anyone outside gets the right to write |
| **Sessions hear when a search ran without the embedder** | The session hook prints one line above such matches, and one when there are none; the report counts these searches. REST already sends `search_note` and the header `X-KB-Search-Note` | With the next hook release |
| **Newer MCP library** (`mcp` 2.x, `fastmcp` 4.x) | On claude.ai and the phone, choosing a mailbox with a tap instead of answering a question in the chat | Both libraries are stable and claude.ai supports it |
| **GitHub Copilot sessions** | Copilot sessions become knowledge on their own, as Claude Code sessions do ([COPILOT.md](COPILOT.md)) | GitHub documents its hooks and the format of its transcripts |
| **Sign-in with a password** | Access to the web page for a person without a Google account | Someone needs it |
| **Splitting source snippets with Tree-sitter** | Better pieces of longer source files (verdict V8) | The golden set shows misses on code |
| **Signed hook releases, automatic updates** | Each rollout signs the hook release with a key kept on the server (never in a container). Every machine checks the signature before it installs, updates itself seven days after a release (at once if it is marked stable), and rolls back when the new version fails its check (owner decisions 2026-12-22) | Planned for the week of 01-04 |


An RTX 5080 extractor saves roughly the shorter of its remote lane and the local lanes only
if those lanes overlap; without overlap it saves only the card-speed difference and one local
load. Subtract embedder reloads in either case. Before choosing a model, measure whether it
and qwen3-embedding co-reside at num_ctx 16384 and the configured OLLAMA_MAX_LOADED_MODELS;
query embeds must remain available during the nightly pass.
