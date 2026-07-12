-- 0008_commit_files_unique.sql - Phase 7 (ticket 51): idempotency for commit_files.
--
-- WHAT: add a UNIQUE index on commit_files(sha, path). The table (created in 0001) carried only
-- a NON-unique index on sha (ix_commit_files_sha), so `INSERT OR IGNORE INTO commit_files` had
-- nothing to dedupe on and a re-harvest would duplicate every per-file row.
--
-- WHY: harvest_git_mirror now populates commit_files from the numstat parse_log already parses
-- (ticket 51). A commit's per-(sha, path) numstat is IMMUTABLE - the same SHA always yields the
-- same path/insertions/deletions - so ignoring a re-insert of an already-stored (sha, path) is
-- correct. This unique index is what makes the INSERT OR IGNORE idempotent, so an incremental
-- re-run and a --full backfill both add no duplicate rows.
--
-- Safe to add: commit_files has 0 rows in every existing db (harvest never populated it before
-- this ticket), so there is no pre-existing duplicate that could make CREATE UNIQUE INDEX fail.
--
-- Idempotency: CREATE UNIQUE INDEX IF NOT EXISTS like 0001-0007; the migration runner
-- (worklog/db.py apply_migrations) records this version in schema_migrations so a re-run is a
-- no-op regardless. ASCII only.

CREATE UNIQUE INDEX IF NOT EXISTS ix_commit_files_sha_path ON commit_files(sha, path);
