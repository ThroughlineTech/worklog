"""1.1 - schema + migrations are complete and idempotent."""

from worklog import db as dbmod

EXPECTED_TABLES = {
    "repos", "commits", "commit_machines", "commit_files", "authors", "projects",
    "repo_resolver", "repo_exclude", "github_prs", "github_issues", "plane_tickets",
    "plane_events", "machines", "harvest_runs", "config", "schema_migrations",
    # Phase 6 (0005_corpus_grouping.sql) corpus + grouping tables.
    "repo_files", "plane_comments", "github_tags", "report_groups",
    # Phase 6 follow-up (0006_report_cache.sql, ticket 45) map/reduce response cache.
    "report_cache",
    # Phase 7 (0009_project_profiles.sql, ticket 52) first-encounter baseline profile.
    "project_profiles",
    # Phase 7 (0010_repo_file_versions.sql, ticket 53) doc/manifest evolution index.
    "repo_file_versions",
}

# Phase 6 (0005) columns added to existing tables via ALTER TABLE ... ADD COLUMN,
# as {table: column}. table_info(table) must report each column after migrations.
EXPECTED_NEW_COLUMNS = {
    "commits": "body",
    "plane_tickets": "description",
    "github_prs": "body",
    "github_issues": "body",
    "projects": "domain",
}
EXPECTED_VIEWS = {
    "v_dan_commits", "v_dan_active_days", "v_daily_project", "v_project_active_days",
    "v_cooccurrence", "v_hours_factor", "v_hours", "v_active_commits",
}


def _objects(conn, kind):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type=?", (kind,))}


def _all_versions():
    return [v for v, _ in dbmod.discover_migrations()]


def _columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def test_migrations_create_all_tables_and_views(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    applied = dbmod.apply_migrations(conn, now_utc="2026-07-08T00:00:00+00:00")
    assert applied == _all_versions()  # every discovered migration applied, in order
    assert 1 in applied
    assert EXPECTED_TABLES <= _objects(conn, "table")
    assert EXPECTED_VIEWS == _objects(conn, "view")


def test_migrations_are_idempotent(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    first = dbmod.apply_migrations(conn, now_utc="2026-07-08T00:00:00+00:00")
    second = dbmod.apply_migrations(conn, now_utc="2026-07-08T00:00:00+00:00")
    assert first == _all_versions()
    assert second == []  # nothing new applied on the second run
    rows = [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
    assert rows == _all_versions()


def test_migrations_add_phase6_columns(tmp_path):
    # 0005 adds body/description/domain columns to existing tables via ADD COLUMN.
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn, now_utc="2026-07-08T00:00:00+00:00")
    for table, column in EXPECTED_NEW_COLUMNS.items():
        assert column in _columns(conn, table), f"{table}.{column} missing after migrations"


def test_commits_sha_is_primary_key_dedup(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    conn.execute("INSERT INTO repos(repo_id) VALUES ('r1')")
    conn.execute("INSERT INTO commits(sha, repo_id) VALUES ('abc', 'r1')")
    conn.execute("INSERT OR IGNORE INTO commits(sha, repo_id) VALUES ('abc', 'r1')")
    n = conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0]
    assert n == 1  # union by SHA: second insert is ignored
