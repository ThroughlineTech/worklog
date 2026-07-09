-- 0003_active_commits_view.sql - hygiene-only view shared by v_dan_commits and
-- query.py's non-Dan author filter (Phase 3 audit follow-up: the generic author path in
-- query._author_base_sql duplicated v_dan_commits' is_merge/is_excluded WHERE clause in
-- Python instead of reusing it). v_dan_commits keeps its own definition (untouched, so
-- already-applied deployments see no behavior change there); this view just factors the
-- shared hygiene filter out for the non-primary-author case to query against directly.

CREATE VIEW IF NOT EXISTS v_active_commits AS
SELECT c.sha, c.repo_id, c.author_email, c.author_name,
       c.authored_utc, c.authored_local, c.authored_date_local,
       c.subject, c.insertions, c.deletions, c.files_changed,
       r.project_slug, r.family
FROM commits c
JOIN repos r ON r.repo_id = c.repo_id
WHERE c.is_merge = 0 AND r.is_excluded = 0;
