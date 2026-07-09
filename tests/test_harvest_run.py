"""Phase 5 / ticket 24 (5.1): harvest runs are recorded in harvest_runs.

Covers worklog/harvest_run.py directly (count_commits tolerance, record() field mapping) and
the integration path that the scheduled systemd harvest actually exercises: cli.main([...,
"harvest", ...]) must leave exactly one harvest_runs row per invocation, with commits_added
equal to the union-by-SHA delta over the run. The harvesters are stubbed the same way
tests/test_web.py stubs them (swap cli._SOURCE_MODULES entries) so no network/git/ssh is
touched - the point under test is the recording, not the harvesting.
"""

import sqlite3

from worklog import cli
from worklog import db as dbmod
from worklog import harvest_run


def _migrated_db(tmp_path, name="run.db"):
    conn = dbmod.connect(tmp_path / name)
    dbmod.apply_migrations(conn)
    conn.close()
    return tmp_path / name


# ------------------------------------------------------------------- count_commits


def test_count_commits_missing_table_is_zero(tmp_path):
    # A brand-new db path with no schema yet (harvesters migrate on first run) must read as
    # zero, not raise - this is the before-count on a first-ever harvest.
    assert harvest_run.count_commits(tmp_path / "fresh.db") == 0


def test_count_commits_counts_rows(tmp_path):
    db = _migrated_db(tmp_path)
    conn = dbmod.connect(db)
    conn.execute("INSERT INTO repos(repo_id) VALUES ('r1')")
    conn.executemany(
        "INSERT INTO commits(sha, repo_id) VALUES (?, 'r1')",
        [("s1",), ("s2",), ("s3",)],
    )
    conn.commit()
    conn.close()
    assert harvest_run.count_commits(db) == 3


# ------------------------------------------------------------------- record()


def test_record_writes_row_with_summary_notes(tmp_path):
    db = _migrated_db(tmp_path)
    run_id = harvest_run.record(
        db,
        sources=["git_mirror", "plane"],
        started_utc="2026-07-09T10:00:00+00:00",
        finished_utc="2026-07-09T10:05:00+00:00",
        commits_added=7,
        results=[("git_mirror", 0), ("plane", 1)],
        full=True,
        machines=["dev-windows"],
    )
    conn = dbmod.connect(db)
    try:
        row = conn.execute(
            "SELECT run_id, started_utc, finished_utc, sources, commits_added, notes "
            "FROM harvest_runs"
        ).fetchall()
    finally:
        conn.close()
    assert len(row) == 1
    r = row[0]
    assert r["run_id"] == run_id
    assert r["started_utc"] == "2026-07-09T10:00:00+00:00"
    assert r["finished_utc"] == "2026-07-09T10:05:00+00:00"
    assert r["sources"] == "git_mirror,plane"
    assert r["commits_added"] == 7
    # notes summarize per-source exit codes + the full flag + machines, ASCII, no schema change.
    assert r["notes"] == "git_mirror=ok,plane=exit1,full,machines=dev-windows"


# ------------------------------------------------------------ cli harvest integration


class _FakeHarvester:
    """Stand-in for a harvest_* module: its main(argv) inserts `n` commits into the db_path it
    is handed (argv[0]) so the before/after delta is deterministic, then returns `rc`."""

    def __init__(self, n=0, rc=0):
        self.n = n
        self.rc = rc
        self.calls = []

    def main(self, argv):
        self.calls.append(list(argv))
        db_path = argv[0]
        conn = dbmod.connect(db_path)
        try:
            conn.execute("INSERT OR IGNORE INTO repos(repo_id) VALUES ('r_fake')")
            for i in range(self.n):
                conn.execute(
                    "INSERT OR IGNORE INTO commits(sha, repo_id) VALUES (?, 'r_fake')",
                    (f"sha_{db_path}_{i}",),
                )
            conn.commit()
        finally:
            conn.close()
        return self.rc


def test_cli_harvest_records_one_run_with_commit_delta(tmp_path, monkeypatch):
    db = _migrated_db(tmp_path)
    fake = _FakeHarvester(n=4, rc=0)
    monkeypatch.setitem(cli._SOURCE_MODULES, "git_mirror", fake)

    rc = cli.main(["--db", str(db), "harvest", "--sources", "git_mirror"])
    assert rc == 0
    assert fake.calls == [[str(db)]]

    conn = dbmod.connect(db)
    try:
        rows = conn.execute(
            "SELECT sources, commits_added, notes, started_utc, finished_utc FROM harvest_runs"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0]["sources"] == "git_mirror"
    assert rows[0]["commits_added"] == 4
    assert rows[0]["notes"] == "git_mirror=ok"
    assert rows[0]["started_utc"] and rows[0]["finished_utc"]


def test_cli_harvest_records_failure_in_notes(tmp_path, monkeypatch):
    db = _migrated_db(tmp_path)
    ok = _FakeHarvester(n=2, rc=0)
    bad = _FakeHarvester(n=0, rc=1)
    monkeypatch.setitem(cli._SOURCE_MODULES, "git_mirror", ok)
    monkeypatch.setitem(cli._SOURCE_MODULES, "plane", bad)

    rc = cli.main(["--db", str(db), "harvest", "--sources", "git_mirror,plane"])
    # a non-zero source makes the CLI exit non-zero, but the run is still recorded.
    assert rc == 1

    conn = dbmod.connect(db)
    try:
        row = conn.execute(
            "SELECT sources, commits_added, notes FROM harvest_runs"
        ).fetchone()
    finally:
        conn.close()
    assert row["sources"] == "git_mirror,plane"
    assert row["commits_added"] == 2
    assert row["notes"] == "git_mirror=ok,plane=exit1"
