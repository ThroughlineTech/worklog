-- 0009_project_profiles.sql - Phase 7 (ticket 52, 7.4): first-encounter baseline profile.
--
-- WHAT: one row per project holding a distilled baseline PROFILE - a factual foundation every
-- downstream report (the map header, the Spotlight page, the seeded projects.description) starts
-- from. profile_md is the stored markdown (a DETERMINISTIC facts section - language mix, parsed
-- manifest dependencies, a directory-structure sketch, repos/dates/counts - plus ONE optional
-- api-router distillation of the README + top-ranked docs into short profile prose), sources_json
-- is the list of doc paths actually fed to the model, and coverage_json is the graceful
-- found-vs-missing record (readme found y/n, docs count, manifests found, commit bodies y/n, file
-- source mirror|ssh|none) so a report can SAY "profile built without README" instead of fabricating.
--
-- WHY: worklog/profile.py generates this at the END of a harvest for any project whose
-- corpus_fingerprint CHANGED. corpus_fingerprint is a sha256 over the project's input blob_shas
-- plus its commit high-water, so refresh is incremental + idempotent: an unchanged project
-- regenerates NOTHING and makes zero api-router calls on re-harvest (the fingerprint gate).
--
-- Idempotency: CREATE TABLE IF NOT EXISTS like 0001-0008; the migration runner
-- (worklog/db.py apply_migrations) records this version in schema_migrations so a re-run is a
-- no-op regardless. The generator UPSERTs on the project_slug PK, so re-generating a changed
-- project replaces its one row in place. ASCII only.

CREATE TABLE IF NOT EXISTS project_profiles (
  project_slug       TEXT PRIMARY KEY,
  generated_utc      TEXT,
  corpus_fingerprint TEXT,
  profile_md         TEXT,
  sources_json       TEXT,
  coverage_json      TEXT
);
