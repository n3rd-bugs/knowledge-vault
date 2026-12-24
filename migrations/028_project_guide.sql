-- 028_project_guide.sql — what a stranger has to know to read a project's sessions.
-- ADDITIVE only (CLAUDE.md rule 5): two new columns.
--
-- A guide is at most ten lines by the owner: what the project is, which words need explaining,
-- what is worth keeping (kbcore.project_guide). guide_at says since when it stands. Both are
-- NULL for a project without one, and never only one of them.

-- As in 022: do not wait behind a running backup with everything that names a project waiting
-- behind us. If it gives up: run "make migrate" again.
SET LOCAL lock_timeout = '5s';

ALTER TABLE projects ADD COLUMN IF NOT EXISTS guide TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS guide_at TIMESTAMPTZ
  CHECK ((guide IS NULL) = (guide_at IS NULL));
