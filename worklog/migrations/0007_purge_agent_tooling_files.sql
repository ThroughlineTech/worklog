-- 0007_purge_agent_tooling_files.sql - Phase 7 (ticket 49): one-time purge of committed
-- agent-tooling files that were snapshotted into repo_files BEFORE classify_file learned to
-- exclude them (this migration ships with that classify_file change). Their contents are
-- session logs, transcripts, and machine config with no narrative value; left in place they
-- starve the per-project report budget (danrichardson/tradetrack2 committed .build/sessions/*
-- logs that ranked ahead of real docs and filled the whole map corpus).
--
-- WHAT: delete every repo_files row whose path has a segment equal to one of the five
-- agent-tooling dir names - either a LEADING segment (".build/...") or a NESTED one
-- (".../.build/..."). Paths are stored with forward slashes (see harvest_git_mirror /
-- store.upsert_repo_file), so the LIKE patterns match on '/'. None of these names contain a
-- LIKE '_' or '%' metacharacter, so no ESCAPE clause is needed. .github is intentionally left
-- alone (CI manifests have value), matching classify_file's exclusion set.
--
-- Idempotency: the migration runner (worklog/db.py apply_migrations) records this version in
-- schema_migrations, so a re-run is skipped entirely. The DELETE is itself idempotent - after
-- the first run no matching rows remain, so a re-run (or a run against a db that never
-- harvested such files) matches nothing and is a no-op. ASCII only.

DELETE FROM repo_files
WHERE path LIKE '.build/%'  OR path LIKE '%/.build/%'
   OR path LIKE '.understand-anything/%' OR path LIKE '%/.understand-anything/%'
   OR path LIKE '.claude/%' OR path LIKE '%/.claude/%'
   OR path LIKE '.vscode/%' OR path LIKE '%/.vscode/%'
   OR path LIKE '.idea/%'   OR path LIKE '%/.idea/%';
