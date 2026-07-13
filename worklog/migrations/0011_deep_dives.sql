-- 0011_deep_dives.sql - Plan A (Deep-dive engine, brief 01): a human-authored origin seed per
-- project plus an append-only history of every deep dive ever generated for it.
--
-- WHAT: two tables. deep_dive_seeds holds ONE hand-written origin seed per project (its
-- project_slug PK): the visibility the operator chose, an origin_note (the human framing/story a
-- dive should start from), and must_include / must_avoid steering text - the durable, editable
-- input that survives across every regeneration. deep_dives is the APPEND-ONLY log: one row per
-- dive ever produced (kind recon|draft|revision), each stamping the params_json + steer that drove
-- it, the prompt_version, the corpus_fingerprint the corpus had AT GENERATION TIME, and the
-- rendered outputs (markdown, mdx, lint_json, narrated flag). parent_id links a revision back to
-- the dive it was revised from (NULL for a fresh recon/draft), so the version history is a tree.
--
-- WHY: a dive is RETRIEVED, not regenerated - latest_dive / list_dives read straight from
-- deep_dives instead of re-running the model, and nothing is ever mutated in place, so the full
-- lineage is auditable. The stored corpus_fingerprint is what lets the system tell an operator that
-- a dive was written against a corpus that has since MOVED: compare a dive's stored fingerprint
-- against worklog/profile.py compute_fingerprint(conn, slug) (the project's CURRENT corpus
-- fingerprint) - if they differ, the dive is stale. The (project_slug, created_utc DESC) index
-- makes "newest dive for this project" and the per-project history read cheap.
--
-- Idempotency: CREATE TABLE / CREATE INDEX IF NOT EXISTS like 0001-0010; the migration runner
-- (worklog/db.py apply_migrations) records this version in schema_migrations so a re-run is a
-- no-op regardless. deep_dives.id is INTEGER PRIMARY KEY AUTOINCREMENT (the exact form SQLite
-- requires for a monotonic, never-reused rowid). Seed upserts go through the project_slug PK.
-- ASCII only.

CREATE TABLE IF NOT EXISTS deep_dive_seeds (
  project_slug TEXT PRIMARY KEY,
  visibility   TEXT,
  origin_note  TEXT,
  must_include TEXT,
  must_avoid   TEXT,
  updated_utc  TEXT
);

CREATE TABLE IF NOT EXISTS deep_dives (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  project_slug       TEXT,
  created_utc        TEXT,
  kind               TEXT,               -- recon | draft | revision
  parent_id          INTEGER,            -- the dive this was revised from; NULL for recon/draft
  params_json        TEXT,
  steer              TEXT,
  prompt_version     TEXT,
  corpus_fingerprint TEXT,               -- the corpus fingerprint AT GENERATION TIME (staleness key)
  markdown           TEXT,
  mdx                TEXT,
  lint_json          TEXT,
  narrated           INTEGER
);

CREATE INDEX IF NOT EXISTS ix_deep_dives_slug_created
  ON deep_dives(project_slug, created_utc DESC);
