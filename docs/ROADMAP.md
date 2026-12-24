# Future plans

What is not built yet, and what would start it. Nothing here is in progress. An entry leaves this page when it is
built or dropped; finished work is in the git history.

| Plan | What it gives | Starts when |
|---|---|---|
| **One search over all repositories of a client** | The projects of one client read each other since December (`KB_PROJECT_GROUPS`, PLAN.md §10). Still to come: a search over a whole group on request, and links between near-identical notes of one client | The access log shows that sessions read notes of the other projects in their group |
| **A page that shows who wrote what** | One page with everything a person or machine other than the owner saved or replaced. The access log already records it, but nothing shows it | **Before** anyone outside gets the right to write |
| **The status of a session without delay** | The hooks tell the KB after each turn where the session stands, and at a typed answer that it waits no more. Today the page `/status` learns both 5 to 35 minutes later, with the next piece of text | The page is in use (looks on 5 of 14 days, `kb tools`), and its delay is what disturbs |
| **The reranker looks further and scores evenly** | It reads the first 20 candidates of a search, so a good answer at place 48 is never seen: the one question of the search test that still fails. And its score of a text moves a little with the other texts in the same request, so that a tenth of all searches would show another third note if the candidates came in another order. A 16-bit file of the model may end that | At the next review of the ranking, with a timing test. Both need room on the graphics card beside the largest model of the night |
| **Newer MCP library** (`mcp` 2.x, `fastmcp` 4.x) | On claude.ai and the phone, choosing a mailbox with a tap instead of answering a question in the chat | Both libraries are stable and claude.ai supports it |
| **GitHub Copilot sessions** | Copilot sessions become knowledge on their own, as Claude Code sessions do ([COPILOT.md](COPILOT.md)) | GitHub documents its hooks and the format of its transcripts |
| **Sign-in with a password** | Access to the web page for a person without a Google account | Someone needs it |
| **Splitting source snippets with Tree-sitter** | Better pieces of longer source files (verdict V8) | The golden set shows misses on code |
| **A second graphics card for the nightly pass** | More sessions read in one night. It only helps where both cards work at the same time | Measured at the end of December: reading takes longer than the night |
