-- 022_mail_channels.sql — channels for session mail (owner decision 2026-12-18).
-- ADDITIVE only (CLAUDE.md rule 5): three new tables, two new columns.
--
-- A channel is a named place for one topic, open to sessions of any project. Examples: who
-- uses the CPU of a server and when; which data sets are ready. Every channel has a purpose,
-- and every session that can use mail sees every channel: there are no hidden ones. A session
-- asks to join by itself, and only the owner lets it in.
--
-- NOT KNOWLEDGE, like all session mail (021): never searched, recalled or extracted, and
-- nothing is deleted. A member that left, a closed channel and a post taken down keep their
-- rows, with the time it happened.

-- A running backup reads every table. Without this, the ALTERs below would wait for it, and
-- all mail would wait behind them. If it gives up: run "make migrate" again after the backup.
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS mail_channels (
  id         BIGSERIAL PRIMARY KEY,
  name       TEXT        NOT NULL,
  purpose    TEXT        NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  closed_at  TIMESTAMPTZ
);
-- A closed channel keeps its row and its posts. Its name is free for a new channel.
CREATE UNIQUE INDEX IF NOT EXISTS mail_channels_open_name_idx
  ON mail_channels (name) WHERE closed_at IS NULL;

CREATE TABLE IF NOT EXISTS mail_members (
  channel_id  BIGINT      NOT NULL REFERENCES mail_channels(id),
  address     TEXT        NOT NULL,
  reason      TEXT        NOT NULL,   -- why the session wants to join, in its own words
  asked_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  approved_at TIMESTAMPTZ,            -- NULL = the owner has not let it in
  ended_at    TIMESTAMPTZ,            -- refused, removed or left
  PRIMARY KEY (channel_id, address)
);
CREATE INDEX IF NOT EXISTS mail_members_address_idx ON mail_members (address);

CREATE TABLE IF NOT EXISTS mail_posts (
  id            BIGSERIAL PRIMARY KEY,
  channel_id    BIGINT      NOT NULL REFERENCES mail_channels(id),
  -- 1, 2, 3 … in each channel. It decides who was first.
  seq           BIGINT      NOT NULL,
  client_id     TEXT        NOT NULL,   -- made by the sender, so a retry posts once
  from_address  TEXT        NOT NULL,
  sent_by       TEXT        NOT NULL,   -- the principal (project@machine) the token proved
  subject       TEXT        NOT NULL,
  body          TEXT        NOT NULL,   -- exactly the bytes the sender sent
  urgent        BOOLEAN     NOT NULL DEFAULT false,
  reply_to      BIGINT      REFERENCES mail_posts(id),
  until_at      TIMESTAMPTZ,            -- it stays on the channel's board until then
  taken_down_at TIMESTAMPTZ,            -- its sender or the owner took it off the board
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (channel_id, seq),
  UNIQUE (from_address, client_id)
);
CREATE INDEX IF NOT EXISTS mail_posts_board_idx
  ON mail_posts (channel_id, until_at) WHERE until_at IS NOT NULL AND taken_down_at IS NULL;
CREATE INDEX IF NOT EXISTS mail_posts_rate_idx ON mail_posts (from_address, created_at);

-- Each member gets its own copy of a post, so that waiting, reading and "done" work exactly
-- as for a direct message.
ALTER TABLE mail_messages ADD COLUMN IF NOT EXISTS post_id BIGINT REFERENCES mail_posts(id);

-- What a session is there for, in its own words. Shown to everyone who can write to it.
ALTER TABLE mail_boxes ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT '';
