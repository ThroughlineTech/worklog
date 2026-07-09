-- 0001_initial.sql - Worklog schema (docs/WORKFLOW.md Section 2) + derived views (Section 5).
--
-- Idempotent by construction: every object uses IF NOT EXISTS, and the migration
-- runner (worklog/db.py) additionally guards on schema_migrations.version so an
-- already-applied migration is skipped. Re-running init on an existing db is a no-op.
--
-- ASCII only. Timestamps are stored twice: UTC and the configured local tz
-- (America/Los_Angeles) so authored_date_local buckets days meaningfully.

-- ---------------------------------------------------------------------------
-- Core tables
-- ---------------------------------------------------------------------------

-- Identity of a logical repo. Dedup key for a repo = normalized remote URL;
-- 'local:<root_commit>' fallback when there is no remote (Section 4.2).
CREATE TABLE IF NOT EXISTS repos (
  repo_id          TEXT PRIMARY KEY,   -- normalized remote (org/name lowercased) or 'local:<root_commit>'
  remote_url       TEXT,
  root_commit      TEXT,
  github_full_name TEXT,
  canonical_name   TEXT,
  project_slug     TEXT,
  family           TEXT,
  primary_language TEXT,
  is_fork          INTEGER DEFAULT 0,
  is_excluded      INTEGER DEFAULT 0   -- fork/vendored/trivial exclusion (Section 4.3); excluded from Dan views
);

-- One row per commit SHA (globally unique) = the union-by-SHA dedup key (Section 4.2).
CREATE TABLE IF NOT EXISTS commits (
  sha                 TEXT PRIMARY KEY,
  repo_id             TEXT REFERENCES repos(repo_id),
  author_email        TEXT,
  author_name         TEXT,
  authored_utc        TEXT,            -- ISO-8601 UTC (e.g. 2026-02-15T03:30:00+00:00)
  authored_local      TEXT,            -- ISO-8601 in LOCAL_TZ
  authored_date_local TEXT,            -- YYYY-MM-DD in LOCAL_TZ (America/Los_Angeles)
  committed_utc       TEXT,
  subject             TEXT,
  insertions          INTEGER,
  deletions           INTEGER,
  files_changed       INTEGER,
  is_merge            INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_commits_repo       ON commits(repo_id);
CREATE INDEX IF NOT EXISTS ix_commits_email      ON commits(author_email);
CREATE INDEX IF NOT EXISTS ix_commits_date_local ON commits(authored_date_local);

-- Provenance: which machine(s) a given SHA was seen on. Many-to-many; a machine is
-- provenance, NOT a multiplier (the union is keyed on sha, not (sha, machine)).
CREATE TABLE IF NOT EXISTS commit_machines (
  sha     TEXT,
  machine TEXT,
  PRIMARY KEY (sha, machine)
);

-- Optional per-file churn (lang/area breakdown).
CREATE TABLE IF NOT EXISTS commit_files (
  sha        TEXT,
  path       TEXT,
  insertions INTEGER,
  deletions  INTEGER,
  lang       TEXT
);
CREATE INDEX IF NOT EXISTS ix_commit_files_sha ON commit_files(sha);

-- Author identity (Section 4.2). is_primary=1 => credited to Dan; collaborators are 0.
-- Upstream-fork authors are NOT seeded here; their commits are dropped via repo exclusion
-- and/or by never matching a primary/collaborator email.
CREATE TABLE IF NOT EXISTS authors (
  email          TEXT PRIMARY KEY,
  canonical_name TEXT,
  is_primary     INTEGER
);

CREATE TABLE IF NOT EXISTS projects (
  project_slug TEXT PRIMARY KEY,
  display_name TEXT,
  family       TEXT,
  description  TEXT,
  status       TEXT
);

-- repo canonical-name / path glob -> project_slug (Section 4.3 resolver, seed data).
CREATE TABLE IF NOT EXISTS repo_resolver (
  pattern      TEXT PRIMARY KEY,   -- fnmatch glob against canonical_name or src-relative path
  project_slug TEXT REFERENCES projects(project_slug)
);

-- Repos to drop entirely (forks / vendored / trivial), Section 4.3.
CREATE TABLE IF NOT EXISTS repo_exclude (
  pattern TEXT PRIMARY KEY          -- fnmatch glob against canonical_name or src-relative path
);

CREATE TABLE IF NOT EXISTS github_prs (
  id          TEXT PRIMARY KEY,
  repo_id     TEXT REFERENCES repos(repo_id),
  number      INTEGER,
  title       TEXT,
  author      TEXT,
  state       TEXT,
  created_utc TEXT,
  merged_utc  TEXT,
  closed_utc  TEXT,
  url         TEXT
);

CREATE TABLE IF NOT EXISTS github_issues (
  id          TEXT PRIMARY KEY,
  repo_id     TEXT REFERENCES repos(repo_id),
  number      INTEGER,
  title       TEXT,
  author      TEXT,
  state       TEXT,
  created_utc TEXT,
  closed_utc  TEXT,
  url         TEXT
);

CREATE TABLE IF NOT EXISTS plane_tickets (
  id            TEXT PRIMARY KEY,
  project       TEXT,
  identifier    TEXT,
  title         TEXT,
  state         TEXT,
  priority      TEXT,
  assignee      TEXT,
  estimate      REAL,
  created_utc   TEXT,
  updated_utc   TEXT,
  completed_utc TEXT,
  url           TEXT,
  project_slug  TEXT
);

CREATE TABLE IF NOT EXISTS plane_events (
  ticket_id  TEXT,
  at_utc     TEXT,
  type       TEXT,
  from_state TEXT,
  to_state   TEXT,
  actor      TEXT
);
CREATE INDEX IF NOT EXISTS ix_plane_events_ticket ON plane_events(ticket_id);

CREATE TABLE IF NOT EXISTS machines (
  name            TEXT PRIMARY KEY,
  ssh_target      TEXT,
  src_root        TEXT,
  os              TEXT,
  last_harvest_utc TEXT,
  online_last_utc  TEXT
);

CREATE TABLE IF NOT EXISTS harvest_runs (
  run_id        TEXT PRIMARY KEY,
  started_utc   TEXT,
  finished_utc  TEXT,
  sources       TEXT,
  commits_added INTEGER,
  notes         TEXT
);

-- Non-secret runtime config (Section 5): hours-model intensity factors, local tz, etc.
-- Keyed strings so the UI can re-run "what-if" intensities. Factors are stored as
-- 'hours_factor.YYYY-MM' -> factor.
CREATE TABLE IF NOT EXISTS config (
  key   TEXT PRIMARY KEY,
  value TEXT
);

-- ---------------------------------------------------------------------------
-- Derived views (Section 2 "Derived views" + Section 5 hours model)
-- ---------------------------------------------------------------------------

-- Base of every Dan-focused rollup: primary-author, non-merge commits in non-excluded
-- repos, carrying the resolved project_slug/family. Union-by-SHA is implicit: commits.sha
-- is the PK, so a SHA seen on several machines is exactly one row here.
CREATE VIEW IF NOT EXISTS v_dan_commits AS
SELECT c.sha, c.repo_id, c.author_email, c.author_name,
       c.authored_utc, c.authored_local, c.authored_date_local,
       c.insertions, c.deletions, c.files_changed,
       r.project_slug, r.family
FROM commits c
JOIN authors a ON a.email = c.author_email AND a.is_primary = 1
JOIN repos   r ON r.repo_id = c.repo_id
WHERE c.is_merge = 0 AND r.is_excluded = 0;

-- Total distinct Dan active days (the "118" in the Section 8 oracle).
CREATE VIEW IF NOT EXISTS v_dan_active_days AS
SELECT COUNT(DISTINCT authored_date_local) AS active_days FROM v_dan_commits;

-- (day, project) -> commits, churn, distinct repos.
CREATE VIEW IF NOT EXISTS v_daily_project AS
SELECT authored_date_local,
       project_slug,
       COUNT(*)                                              AS commits,
       COALESCE(SUM(insertions),0) + COALESCE(SUM(deletions),0) AS churn,
       COUNT(DISTINCT repo_id)                               AS distinct_repos
FROM v_dan_commits
WHERE project_slug IS NOT NULL
GROUP BY authored_date_local, project_slug;

-- project -> distinct active days.
CREATE VIEW IF NOT EXISTS v_project_active_days AS
SELECT project_slug,
       COUNT(DISTINCT authored_date_local) AS active_days
FROM v_dan_commits
WHERE project_slug IS NOT NULL
GROUP BY project_slug;

-- project x project -> shared active days (simultaneity heatmap). Unordered pairs (a<b).
CREATE VIEW IF NOT EXISTS v_cooccurrence AS
SELECT a.project_slug AS project_a,
       b.project_slug AS project_b,
       COUNT(*)       AS shared_active_days
FROM v_daily_project a
JOIN v_daily_project b
  ON a.authored_date_local = b.authored_date_local
 AND a.project_slug < b.project_slug
GROUP BY a.project_slug, b.project_slug;

-- Monthly intensity factors as a tidy (month, factor) view over config.
CREATE VIEW IF NOT EXISTS v_hours_factor AS
SELECT substr(key, length('hours_factor.') + 1) AS month,
       CAST(value AS REAL)                       AS factor
FROM config
WHERE key LIKE 'hours_factor.%';

-- Hours model (Section 5): monthly total = distinct active days x factor; allocation to
-- projects = within-month blend of 60% commit-share + 40% active-day-share. Because both
-- shares sum to 1 across projects within a month, the blend sums to 1 and per-project
-- hours reconcile EXACTLY to the monthly total by construction.
--   NOTE: month totals here are taken over the SAME mapped set (project_slug NOT NULL) as
--   the allocation, so hours reconcile with no leakage. Ticket 1.5 verifies that the
--   resolver maps every Dan repo that carries in-window commits, so this equals the true
--   distinct-active-days total.
CREATE VIEW IF NOT EXISTS v_hours AS
WITH mp AS (
  SELECT substr(authored_date_local, 1, 7) AS month,
         project_slug,
         COUNT(*)                           AS commits,
         COUNT(DISTINCT authored_date_local) AS active_days
  FROM v_dan_commits
  WHERE project_slug IS NOT NULL
  GROUP BY month, project_slug
),
m AS (
  SELECT substr(authored_date_local, 1, 7) AS month,
         COUNT(*)                           AS month_commits,
         COUNT(DISTINCT authored_date_local) AS month_active_days
  FROM v_dan_commits
  WHERE project_slug IS NOT NULL
  GROUP BY month
),
mp_sum AS (
  SELECT month, SUM(active_days) AS sum_proj_active_days FROM mp GROUP BY month
)
SELECT mp.month,
       mp.project_slug,
       mp.commits,
       mp.active_days,
       m.month_active_days,
       f.factor,
       (m.month_active_days * f.factor) AS month_hours,
       ( 0.6 * (CAST(mp.commits AS REAL) / m.month_commits)
       + 0.4 * (CAST(mp.active_days AS REAL) / mp_sum.sum_proj_active_days) ) AS blend,
       (m.month_active_days * f.factor)
         * ( 0.6 * (CAST(mp.commits AS REAL) / m.month_commits)
           + 0.4 * (CAST(mp.active_days AS REAL) / mp_sum.sum_proj_active_days) ) AS hours
FROM mp
JOIN m      ON m.month      = mp.month
JOIN mp_sum ON mp_sum.month = mp.month
LEFT JOIN v_hours_factor f ON f.month = mp.month;
