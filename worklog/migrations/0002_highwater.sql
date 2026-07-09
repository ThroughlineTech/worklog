-- 0002_highwater.sql - per-(repo, source) high-water marks for incremental harvest.
--
-- Section 3: "Track per-(repo, source) high-water marks so re-runs only pull new data."
-- last_authored_utc is the newest authored_utc successfully harvested for that (repo,
-- source); the next incremental run passes it to `git log --since` to skip old history.
-- INSERT OR IGNORE on commits.sha makes any boundary overlap harmless.

CREATE TABLE IF NOT EXISTS harvest_highwater (
  repo_id           TEXT,
  source            TEXT,             -- 'git_mirror', 'git_ssh', ...
  last_authored_utc TEXT,
  last_run_utc      TEXT,
  PRIMARY KEY (repo_id, source)
);
