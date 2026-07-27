"""1.1 - derived views: v_dan_commits filtering + v_hours exact reconciliation (Section 5)."""

from worklog import db as dbmod


def _fixture(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES
          ('dan@freepdx.com','Dan',1),
          ('collaborator@example.com','Alex Collaborator',0);
        INSERT INTO repos(repo_id, project_slug, is_excluded) VALUES
          ('r_a','pA',0),
          ('r_b','pB',0),
          ('r_x','pX',1);
        INSERT INTO config(key,value) VALUES ('hours_factor.2026-02','10.0');
        """
    )
    # helper to add a commit
    def c(sha, repo, email, date, is_merge=0, ins=1, dele=0):
        conn.execute(
            "INSERT INTO commits(sha,repo_id,author_email,authored_date_local,"
            "authored_utc,is_merge,insertions,deletions) VALUES (?,?,?,?,?,?,?,?)",
            (sha, repo, email, date, date + "T12:00:00+00:00", is_merge, ins, dele),
        )

    # pA: 4 dan commits over 3 active days
    c("a1", "r_a", "dan@freepdx.com", "2026-02-01")
    c("a2", "r_a", "dan@freepdx.com", "2026-02-02")
    c("a3", "r_a", "dan@freepdx.com", "2026-02-02")
    c("a4", "r_a", "dan@freepdx.com", "2026-02-03")
    # pB: 2 dan commits over 2 active days
    c("b1", "r_b", "dan@freepdx.com", "2026-02-03")
    c("b2", "r_b", "dan@freepdx.com", "2026-02-04")
    # noise that must be filtered out of every Dan view:
    c("x1", "r_x", "dan@freepdx.com", "2026-02-10")            # excluded repo
    c("e1", "r_a", "collaborator@example.com", "2026-02-05")     # collaborator
    c("m1", "r_a", "dan@freepdx.com", "2026-02-06", is_merge=1)  # merge
    conn.commit()
    return conn


def test_v_dan_commits_filters_excluded_collab_and_merges(tmp_path):
    conn = _fixture(tmp_path)
    shas = {r[0] for r in conn.execute("SELECT sha FROM v_dan_commits")}
    assert shas == {"a1", "a2", "a3", "a4", "b1", "b2"}


def test_v_dan_active_days(tmp_path):
    conn = _fixture(tmp_path)
    days = conn.execute("SELECT active_days FROM v_dan_active_days").fetchone()[0]
    assert days == 4  # 02-01, 02-02, 02-03, 02-04


def test_v_hours_reconciles_to_monthly_total(tmp_path):
    conn = _fixture(tmp_path)
    rows = {r["project_slug"]: r["hours"] for r in conn.execute(
        "SELECT project_slug, hours FROM v_hours WHERE month='2026-02'")}
    # month_hours = 4 active days * 10.0 = 40.0; blend gives pA 0.64, pB 0.36
    assert abs(rows["pA"] - 25.6) < 1e-9
    assert abs(rows["pB"] - 14.4) < 1e-9
    assert abs(sum(rows.values()) - 40.0) < 1e-9  # reconciles EXACTLY to month total


def test_v_cooccurrence_shared_day(tmp_path):
    conn = _fixture(tmp_path)
    # pA and pB both active on 2026-02-03 -> 1 shared active day
    row = conn.execute(
        "SELECT shared_active_days FROM v_cooccurrence WHERE project_a='pA' AND project_b='pB'"
    ).fetchone()
    assert row[0] == 1
