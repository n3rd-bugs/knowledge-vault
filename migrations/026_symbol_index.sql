-- 026_symbol_index.sql — a symbol is looked up in an index instead of in every text.
-- ADDITIVE only (CLAUDE.md rule 5): one extension, two indexes.
--
-- The search looks for a name such as bms_adc_sweep as a whole word (~* '\mname\M', kbcore.search_legs)
-- in all titles and texts. Without an index that read every text: about a second in a third of all
-- searches of the hooks (December 2026, 160,000 chunks), 2 ms with it. pg_trgm comes with Postgres.
--
-- SCHEMA public, by name: the tests run with their own schema first in the search path and drop it with
-- CASCADE. An extension that a test had created there would take the live indexes with it.
--
-- As in 024: readers go on, writers of these tables wait until it is done. Measured on a copy of the
-- live database: 18 s for the texts (91 MB), 1 s for the titles (12 MB). Run it while the nightly
-- pass is idle.
--
-- Titles first, because a save writes items and then chunks: the other way round this file and a save
-- could wait for each other, and Postgres would end one of the two.

SET LOCAL lock_timeout = '5s';
SET LOCAL maintenance_work_mem = '512MB';

CREATE EXTENSION IF NOT EXISTS pg_trgm SCHEMA public;
CREATE INDEX IF NOT EXISTS items_title_trgm_idx ON items USING gin (title public.gin_trgm_ops);
CREATE INDEX IF NOT EXISTS chunks_text_trgm_idx ON chunks USING gin (text public.gin_trgm_ops);
