-- 023_mail_over_mcp.sql — session mail from claude.ai and the phone (owner decision 2026-12-19).
-- ADDITIVE only (CLAUDE.md rule 5): two new columns.
--
-- In a claude.ai chat the owner, signed in with Google, takes over a mailbox that a session
-- already has (kbcore.mail_takeover). The KB then tells the owner's phone about new mail for
-- that mailbox for a while, because nothing can wake such a chat.

-- As in 022: do not wait behind a running backup with all mail waiting behind us. If it gives
-- up: run "make migrate" again after the backup.
SET LOCAL lock_timeout = '5s';

ALTER TABLE mail_boxes ADD COLUMN app_seen_at TIMESTAMPTZ;    -- last used from a claude.ai chat
ALTER TABLE mail_boxes ADD COLUMN app_pushed_at TIMESTAMPTZ;  -- last push about new mail
