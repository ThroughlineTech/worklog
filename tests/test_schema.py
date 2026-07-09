"""1.1 - schema + migrations are complete and idempotent."""

from worklog import db as dbmod

EXPECTED_TABLES = {
    "repos", "commits", "commit_machines", "commit_files", "authors", "projects",
    "repo_resolver", "repo_exclude", "github_prs", "github_issues", "plane_tickets",
    "plane_events", "machines", "harvest_runs", "config", "schema_migrations",
}
EXPECTED_VIEWS = {
    "v_dan_commits", "v_dan_active_days", "v_daily_project", "v_project_active_days",
    "v_cooccurrence", "v_hours_factor", "v_hours",
}


def _objects(conn, kind):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type=?", (kind,))}


def test_migrations_create_all_tables_and_views(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    applied = dbmod.apply_migrations(conn, now_utc="2026-07-08T00:00:00+00:00")
    assert applied == [1]
    assert EXPECTED_TABLES <= _objects(conn, "table")
    assert EXPECTED_VIEWS == _objects(conn, "view")


def test_migrations_are_idempotent(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    first = dbmod.apply_migrations(conn, now_utc="2026-07-08T00:00:00+00:00")
    second = dbmod.apply_migrations(conn, now_utc="2026-07-08T00:00:00+00:00")
    assert first == [1]
    assert second == []  # nothing new applied on the second run
    rows = list(conn.execute("SELECT version FROM schema_migrations"))
    assert [r[0] for r in rows] == [1]


def test_commits_sha_is_primary_key_dedup(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    conn.execute("INSERT INTO repos(repo_id) VALUES ('r1')")
    conn.execute("INSERT INTO commits(sha, repo_id) VALUES ('abc', 'r1')")
    conn.execute("INSERT OR IGNORE INTO commits(sha, repo_id) VALUES ('abc', 'r1')")
    n = conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0]
    assert n == 1  # union by SHA: second insert is ignored
