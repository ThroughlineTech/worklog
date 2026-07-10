-- 0005_corpus_grouping.sql - Phase 6 (docs/WORKFLOW.md Section 6) storage for the
-- narrative-corpus + cross-reference grouping work. This migration ONLY creates the
-- (empty) storage; each column/table is POPULATED by a LATER ticket in the epic:
--   6.2  commits.body                                  - full commit message body
--   6.3  repo_files                                    - per-repo source/doc snapshots
--   6.4  plane_tickets.description, plane_comments      - ticket body + comment stream
--   6.5  github_prs.body, github_issues.body, github_tags - PR/issue bodies + tags/releases
--   6.6  report_groups, projects.domain                - cross-ref grouping + Domain column
--
-- Idempotency: CREATE TABLE / CREATE INDEX use IF NOT EXISTS like 0001-0004. The
-- ALTER TABLE ... ADD COLUMN statements CANNOT use IF NOT EXISTS (SQLite has no such
-- form for ADD COLUMN), and that is intentionally fine: the migration runner
-- (worklog/db.py apply_migrations) records applied versions in schema_migrations and
-- never re-runs an applied migration, so each ADD COLUMN below runs exactly once.
-- Re-running init on an existing db is a no-op.
--
-- ASCII only. No behavior change yet - the populators land in the tickets noted above.

-- ---------------------------------------------------------------------------
-- 6.2 - full commit message body (subject is already in 0001_initial.sql).
-- ---------------------------------------------------------------------------
ALTER TABLE commits ADD COLUMN body TEXT;

-- ---------------------------------------------------------------------------
-- 6.3 - per-repo file snapshots (source + docs) that feed the narrative corpus.
-- Dedup key for a file = (repo_id, path); is_doc flags README/docs vs. source.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS repo_files (
  repo_id     TEXT,
  path        TEXT,
  blob_sha    TEXT,
  size        INTEGER,
  lang        TEXT,
  content     TEXT,
  is_doc      INTEGER,
  updated_utc TEXT,
  PRIMARY KEY (repo_id, path)
);
CREATE INDEX IF NOT EXISTS ix_repo_files_repo ON repo_files(repo_id);

-- ---------------------------------------------------------------------------
-- 6.4 - Plane ticket body + comment stream (plane_tickets/plane_events are 0001).
-- ---------------------------------------------------------------------------
ALTER TABLE plane_tickets ADD COLUMN description TEXT;

CREATE TABLE IF NOT EXISTS plane_comments (
  ticket_id TEXT,
  at_utc    TEXT,
  actor     TEXT,
  body      TEXT
);
CREATE INDEX IF NOT EXISTS ix_plane_comments_ticket ON plane_comments(ticket_id);

-- ---------------------------------------------------------------------------
-- 6.5 - GitHub PR/issue bodies + tags/releases (github_prs/github_issues are 0001).
-- ---------------------------------------------------------------------------
ALTER TABLE github_prs ADD COLUMN body TEXT;
ALTER TABLE github_issues ADD COLUMN body TEXT;

CREATE TABLE IF NOT EXISTS github_tags (
  repo_id      TEXT,
  name         TEXT,
  target_sha   TEXT,
  created_utc  TEXT,
  is_release   INTEGER,
  release_name TEXT,
  release_body TEXT,
  url          TEXT,
  PRIMARY KEY (repo_id, name)
);
CREATE INDEX IF NOT EXISTS ix_github_tags_repo ON github_tags(repo_id);

-- ---------------------------------------------------------------------------
-- 6.6 - cross-reference report grouping + Domain column on projects (0001).
-- A group_slug collects ordered project_slugs (ordinal) for the cross-ref index.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS report_groups (
  group_slug   TEXT,
  project_slug TEXT,
  ordinal      INTEGER,
  PRIMARY KEY (group_slug, project_slug)
);

ALTER TABLE projects ADD COLUMN domain TEXT;
