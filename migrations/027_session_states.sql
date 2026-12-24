-- 027_session_states.sql — the last words of each session, for the owner's page "status".
-- ADDITIVE only (CLAUDE.md rule 5): one new table.
--
-- A state, not knowledge: one row per session, written over by each new piece of its text
-- (kbcore.session_state) and read by the owner alone (kbcore.session_board). Never searched,
-- embedded, recalled or mined. About 1 KB per session; nothing removes a row.

CREATE TABLE IF NOT EXISTS session_states (
  project     TEXT        NOT NULL,
  session     TEXT        NOT NULL,             -- 'session:<id>', as in ingest_queue.meta.source_uri
  machine     TEXT        NOT NULL DEFAULT '',  -- from the token's name, else what the hook says
  title       TEXT        NOT NULL DEFAULT '',  -- from the transcript, if it has one
  first_words TEXT        NOT NULL DEFAULT '',  -- what a person typed first, 80 characters
  last_at     TIMESTAMPTZ NOT NULL,             -- time of the session's last own record
  answer      TEXT        NOT NULL DEFAULT '',  -- its last answer, the first 300 characters
  asks        TEXT        NOT NULL DEFAULT '',  -- its open question, 200 characters; '' = none
  went_on_at  TIMESTAMPTZ,                      -- a copy (fork) of it has said something since
  PRIMARY KEY (project, session)
);
