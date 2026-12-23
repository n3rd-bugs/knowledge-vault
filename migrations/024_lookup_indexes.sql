-- 024_lookup_indexes.sql — two lookups that read their whole table, once per item.
-- ADDITIVE only (CLAUDE.md rule 5): two indexes.
--
-- chunks.text_hash: every item that is stored asks whether a chunk with the same text has an
-- embedding already (kbcore.ingest). Without an index that reads all chunks (160,000 rows), up
-- to 2,800 times in one night and once in every kb_save.
-- review_queue.item_id: promoting items looks up the open row of each one (kbcore.review_promote).
--
-- A plain CREATE INDEX lets readers through and makes writers of that table wait until it is
-- done; CONCURRENTLY is not possible here, because kbcore.migrate runs a file in one
-- transaction. Measured: 0.06 s for 40,000 rows of 55 MB in memory, so about a second for all
-- chunks, a few more when they come from the disk. Run it while the nightly pass is idle.

-- As in 022: do not wait behind a long write with all other writes waiting behind us. If it
-- gives up: run "make migrate" again.
SET LOCAL lock_timeout = '5s';

CREATE INDEX IF NOT EXISTS chunks_text_hash_idx ON chunks (text_hash);
CREATE INDEX IF NOT EXISTS review_queue_item_idx ON review_queue (item_id);
