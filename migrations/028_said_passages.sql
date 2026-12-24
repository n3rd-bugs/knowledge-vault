-- 028_said_passages.sql — what was said in conversations, in pieces that a word search can find.
-- ADDITIVE only (CLAUDE.md rule 5): two new tables, no change to an existing one.
--
-- A copy, no knowledge: every word here also stands in ingest_queue.content. Both tables can be
-- emptied and filled again (kb said clear, then kb-worker or kb said build). No trust, no item,
-- no embedding; kbcore.said is the only reader, for the owner alone.

CREATE TABLE IF NOT EXISTS said_rows (          -- one row for each queue row that was cut
  queue_id BIGINT PRIMARY KEY,                  -- ingest_queue.id; no foreign key, as in 020
  passages INT,                                 -- 0: nobody said anything new; NULL: could not be cut
  made_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS said_passages (
  id         BIGSERIAL PRIMARY KEY,
  queue_id   BIGINT NOT NULL,
  project    TEXT NOT NULL,
  session_id TEXT NOT NULL,
  said_at    TIMESTAMPTZ NOT NULL,              -- time of the message, not of its arrival
  speaker    TEXT NOT NULL
             CHECK (speaker IN ('person','claude','agent','session','summary','unknown')),
  lead_in    TEXT NOT NULL DEFAULT '',          -- the end of what was said before a person's words
  text       TEXT NOT NULL,                     -- scrubbed with the rules of the day it was cut
  tsv        tsvector GENERATED ALWAYS AS (to_tsvector('simple', lead_in || ' ' || text)) STORED
);

-- The word search, and one session in its order.
CREATE INDEX IF NOT EXISTS said_passages_tsv_idx ON said_passages USING gin (tsv);
CREATE INDEX IF NOT EXISTS said_passages_session_idx ON said_passages (session_id, said_at, id);
