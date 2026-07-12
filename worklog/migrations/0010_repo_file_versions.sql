-- 0010_repo_file_versions.sql - Phase 7 (ticket 53, 7.5): doc/manifest evolution INDEX.
--
-- WHAT: one row per (repo_id, path, blob_sha) recording that a DOC- or MANIFEST-tier file was
-- observed at that content blob at commit `sha` (authored_utc). This is an INDEX ONLY - it
-- stores NO diff text and NO blob content. repo_files (0005) is a HEAD-only snapshot, so the
-- way a doc or a dependency manifest EVOLVED over a window was never queryable; this table adds
-- exactly that evolution axis without duplicating any file content.
--
-- WHY index-not-text: any version's content is recoverable from the bare mirror
-- (`git cat-file blob <blob_sha>`) and any two versions' diff is derivable on demand
-- (`git diff <blobA> <blobB>`). The hub keeps every mirror locally, so a report can build
-- windowed doc/manifest diffs at call time from DB reads + LOCAL git only - no diff/patch text
-- ever persisted, no network at report time (the Phase 6 invariant). harvest_git_mirror.
-- harvest_file_versions populates it by walking `git log --all --no-merges --raw --no-abbrev`
-- and keeping only doc/manifest-tier paths (report._repo_file_rank in (0, 1)).
--
-- Idempotency: the UNIQUE index on (repo_id, path, blob_sha) makes the population
-- `INSERT OR IGNORE` a no-op for an already-recorded version. A file UNCHANGED in the walked
-- window emits no raw line, so it adds NO row; a re-harvest with no doc/manifest change adds
-- ZERO rows. The lookup index on (repo_id, path, authored_utc) serves the windowed
-- changed-files query and the newest-before / newest-upto baseline lookups at report time.
--
-- CREATE TABLE / INDEX IF NOT EXISTS like 0001-0009; the migration runner (worklog/db.py
-- apply_migrations) records this version in schema_migrations so a re-run is a no-op regardless.
-- ASCII only.

CREATE TABLE IF NOT EXISTS repo_file_versions (
  repo_id      TEXT,
  path         TEXT,
  blob_sha     TEXT,
  sha          TEXT,
  authored_utc TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_repo_file_versions_key
  ON repo_file_versions(repo_id, path, blob_sha);
CREATE INDEX IF NOT EXISTS ix_repo_file_versions_lookup
  ON repo_file_versions(repo_id, path, authored_utc);
