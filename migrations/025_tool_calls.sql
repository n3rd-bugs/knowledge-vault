-- 025_tool_calls.sql — how often each MCP tool is called, one row per day and tool.
-- ADDITIVE only (CLAUDE.md rule 5): one new table.
--
-- Half of the tools left no trace when they were used, so nobody could say which ones are
-- needed, or that one fails every time. Numbers only: who called and with what is not here
-- (kbcore.tool_calls). About 30 short rows a day; nothing removes them.

CREATE TABLE IF NOT EXISTS tool_calls (
  day    DATE    NOT NULL,           -- in UTC
  tool   TEXT    NOT NULL,
  calls  INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0, -- of these calls
  PRIMARY KEY (day, tool)
);
