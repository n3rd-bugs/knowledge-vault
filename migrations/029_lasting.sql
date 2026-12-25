-- 029_lasting.sql — a line through the vectors that tells lasting notes from those of one day.
-- ADDITIVE only (CLAUDE.md rule 5): one new table.
--
-- One row is one learning (kbcore.lasting, "kb lasting learn"). The newest row of the present
-- embedder counts. No row is changed or removed: numbers of notes and figures, no words.
--
-- good and other are the marks that were handed in, for this row or an earlier one. The next
-- learning starts from them, also with another embedder. What the review batches said is not
-- among them: that is read anew each time, because a batch can be taken back.

CREATE TABLE IF NOT EXISTS lasting_models (
  id          BIGSERIAL PRIMARY KEY,
  made_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  embed_model TEXT NOT NULL,           -- the embedder of the vectors that it was learned from
  direction   vector(1024) NOT NULL,   -- the score of a note is the cosine of its vector to this
  floors      REAL[] NOT NULL,         -- floors[n]: n percent of the open machine notes score lower
  good        BIGINT[] NOT NULL,       -- notes that were marked as lasting
  other       BIGINT[] NOT NULL,       -- notes that were marked as not lasting
  figures     JSONB NOT NULL           -- how well it tells apart notes that it did not learn from
);
