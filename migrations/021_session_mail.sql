-- 021_session_mail.sql — messages between Claude sessions (owner decision 2026-12-18).
-- ADDITIVE only (CLAUDE.md rule 5): four new tables, no change to any other object.
--
-- Why: two sessions of one project on two machines could only reach each other by a
-- session address, which changes on every restart. A pause announcement was lost that
-- way, and the owner had to confirm each new address by hand. Mail goes to a fixed
-- address instead: project/machine, or project/machine/label.
--
-- NOT KNOWLEDGE. Nothing here is an item, a source or a chunk: it is never embedded,
-- searched, recalled, summarised or extracted. Nothing here is ever deleted by
-- automation either, so the rule-5 carve-out list is unchanged.
--
-- Who may talk to whom is decided in kbcore.mail: the same project, or two projects the
-- owner has put in one pool. A pool is authorization config, like principal_grants.

CREATE TABLE IF NOT EXISTS mail_pools (
  id         BIGSERIAL PRIMARY KEY,
  name       TEXT        NOT NULL UNIQUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mail_pool_projects (
  pool_id  BIGINT      NOT NULL REFERENCES mail_pools(id) ON DELETE CASCADE,
  project  TEXT        NOT NULL,   -- no FK, for the same reason as principal_grants.project
  added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (pool_id, project)
);
CREATE INDEX IF NOT EXISTS mail_pool_projects_project_idx ON mail_pool_projects (project);

-- Presence: one row per address that has ever checked its mail. Telemetry only; a message
-- never depends on it.
CREATE TABLE IF NOT EXISTS mail_boxes (
  address       TEXT PRIMARY KEY,
  project       TEXT        NOT NULL,
  machine       TEXT        NOT NULL,
  label         TEXT        NOT NULL DEFAULT '',
  first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- Set while a session is waiting for mail: it counts as listening until this moment
  -- passes without another check. NULL = it looked once and is not waiting.
  listening_until TIMESTAMPTZ,
  -- How long that session holds ordinary mail before it wakes (its own choice). Urgent
  -- mail is never held.
  hold_seconds  INTEGER     NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS mail_boxes_project_idx ON mail_boxes (project);

CREATE TABLE IF NOT EXISTS mail_messages (
  id           BIGSERIAL PRIMARY KEY,
  -- Made by the SENDER, so a retry after a lost reply stores the message once.
  client_id    TEXT        NOT NULL,
  from_address TEXT        NOT NULL,
  from_project TEXT        NOT NULL,
  sent_by      TEXT        NOT NULL,   -- the principal (project@machine) the token proved
  to_address   TEXT        NOT NULL,
  to_project   TEXT        NOT NULL,
  -- 1, 2, 3 … for each receiver, without gaps: a reader that sees 17 and then 19 knows
  -- that 18 is missing. The id is shared by all mailboxes, so it cannot show that.
  seq          BIGINT      NOT NULL,
  subject      TEXT        NOT NULL,
  body         TEXT        NOT NULL,   -- exactly the bytes the sender sent
  urgent       BOOLEAN     NOT NULL DEFAULT false,
  reply_to     BIGINT      REFERENCES mail_messages(id),
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  read_at      TIMESTAMPTZ,            -- the reader's side confirmed it was shown
  done_at      TIMESTAMPTZ,            -- the reader marked it handled
  UNIQUE (from_address, client_id),
  UNIQUE (to_address, seq)
);
CREATE INDEX IF NOT EXISTS mail_messages_open_idx
  ON mail_messages (to_address, seq) WHERE done_at IS NULL;
CREATE INDEX IF NOT EXISTS mail_messages_rate_idx ON mail_messages (from_address, created_at);
CREATE INDEX IF NOT EXISTS mail_messages_sent_by_idx ON mail_messages (sent_by, created_at);
