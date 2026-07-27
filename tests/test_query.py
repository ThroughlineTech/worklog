"""3.1 - query core (docs/WORKFLOW.md Section 7): recent/project/simultaneous/hours/timeline/search.

Fixtures follow the same style as tests/test_views.py and tests/test_oracle_gate.py's synthetic-db
test: apply migrations, then hand-insert authors/repos/commits/tickets/config directly via SQL (no
real git needed - tests/conftest.py's RepoBuilder is for the harvester tests, which this module does
not touch).
"""

from worklog import config as configmod
from worklog import db as dbmod
from worklog import query
from worklog import seed as seedmod


def _insert_commit(conn, sha, repo, email, date_local, subject="", authored_utc=None,
                    is_merge=0, ins=1, dele=0, machines=(), name=""):
    authored_utc = authored_utc or (date_local + "T12:00:00+00:00")
    conn.execute(
        "INSERT INTO commits(sha, repo_id, author_email, author_name, authored_date_local, "
        "authored_utc, subject, is_merge, insertions, deletions) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (sha, repo, email, name, date_local, authored_utc, subject, is_merge, ins, dele),
    )
    for m in machines:
        conn.execute("INSERT INTO commit_machines(sha, machine) VALUES (?,?)", (sha, m))


def _insert_ticket(conn, ticket_id, project_slug, title, completed_utc=None,
                    updated_utc="2026-02-01T00:00:00+00:00", state="Todo"):
    conn.execute(
        "INSERT INTO plane_tickets(id, project, identifier, title, state, project_slug, "
        "updated_utc, completed_utc) VALUES (?,?,?,?,?,?,?,?)",
        (ticket_id, project_slug, ticket_id, title, state, project_slug, updated_utc, completed_utc),
    )


def _fixture_bucket(tmp_path):
    """pA/pB over Feb 2026: day/week/month bucket math + hours reconciliation + cooccurrence.

    pA: 7 commits over 5 active days - 02-02(x2), 02-03, 02-09, 02-10(x2), 02-11.
        ISO weeks: 02-02/02-03 -> 2026-W06; 02-09/02-10/02-11 -> 2026-W07.
    pB: 3 commits over 2 active days - 02-02, 02-15(x2).
        ISO weeks: 02-02 -> 2026-W06 (shared with pA); 02-15 -> 2026-W07.
    pX: excluded repo noise (is_excluded=1) that must never surface anywhere.
    """
    conn = dbmod.connect(tmp_path / "bucket.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO repos(repo_id, project_slug, family, is_excluded) VALUES
          ('r_a','pA','famA',0),
          ('r_b','pB','famB',0),
          ('r_x','pX','famX',1);
        INSERT INTO config(key, value) VALUES ('hours_factor.2026-02','10.0');
        """
    )
    _insert_commit(conn, "a1", "r_a", "dan@freepdx.com", "2026-02-02", ins=6, machines=("dev-windows",))
    _insert_commit(conn, "a2", "r_a", "dan@freepdx.com", "2026-02-02", ins=4)
    _insert_commit(conn, "a3", "r_a", "dan@freepdx.com", "2026-02-03", ins=5)
    _insert_commit(conn, "a4", "r_a", "dan@freepdx.com", "2026-02-09", ins=3, machines=("dev-mac",))
    _insert_commit(conn, "a5", "r_a", "dan@freepdx.com", "2026-02-10", ins=5)
    _insert_commit(conn, "a6", "r_a", "dan@freepdx.com", "2026-02-10", ins=3)
    _insert_commit(conn, "a7", "r_a", "dan@freepdx.com", "2026-02-11", ins=2)
    _insert_commit(conn, "b1", "r_b", "dan@freepdx.com", "2026-02-02", ins=4)
    _insert_commit(conn, "b2", "r_b", "dan@freepdx.com", "2026-02-15", ins=3)
    _insert_commit(conn, "b3", "r_b", "dan@freepdx.com", "2026-02-15", ins=3)
    _insert_commit(conn, "x1", "r_x", "dan@freepdx.com", "2026-02-10", ins=99)  # excluded, must vanish

    _insert_ticket(conn, "T1", "pA", "pA open ticket", completed_utc=None)
    _insert_ticket(conn, "T2", "pA", "pA closed ticket", completed_utc="2026-02-10T00:00:00+00:00")
    _insert_ticket(conn, "T3", "pB", "pB open ticket", completed_utc=None)
    conn.commit()
    return conn


def _fixture_recent(tmp_path):
    """pA/pB in June 2026 (+1 stale Jan commit) for recent()'s window/ranking + search()'s text match.

    Dataset max authored_date_local is 2026-06-15 (pB's only commit), so recent(days=14) windows
    to [2026-06-02, 2026-06-15]: every June commit is in-window, the 2026-01-01 commit is not.
    """
    conn = dbmod.connect(tmp_path / "recent.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO repos(repo_id, project_slug, is_excluded) VALUES ('r_a','pA',0), ('r_b','pB',0);
        """
    )
    _insert_commit(conn, "c1", "r_a", "dan@freepdx.com", "2026-06-10",
                    subject="pA: setup widget scaffolding", authored_utc="2026-06-10T09:00:00+00:00",
                    ins=20, dele=5)
    _insert_commit(conn, "c2", "r_a", "dan@freepdx.com", "2026-06-10",
                    subject="pA: unrelated tweak", authored_utc="2026-06-10T15:00:00+00:00",
                    ins=2, dele=1)
    _insert_commit(conn, "c3", "r_a", "dan@freepdx.com", "2026-06-11",
                    subject="pA: fix widget bug", authored_utc="2026-06-11T10:00:00+00:00",
                    ins=10, dele=2)
    _insert_commit(conn, "c4", "r_a", "dan@freepdx.com", "2026-06-12",
                    subject="pA: refactor widget code", authored_utc="2026-06-12T09:00:00+00:00",
                    ins=8, dele=3)
    _insert_commit(conn, "c5", "r_a", "dan@freepdx.com", "2026-06-12",
                    subject="pA: docs update", authored_utc="2026-06-12T14:00:00+00:00",
                    ins=1, dele=0)
    _insert_commit(conn, "c6", "r_a", "dan@freepdx.com", "2026-06-13",
                    subject="pA: finish widget feature", authored_utc="2026-06-13T10:00:00+00:00",
                    ins=15, dele=0)
    _insert_commit(conn, "d1", "r_b", "dan@freepdx.com", "2026-06-15",
                    subject="pB: unrelated work", authored_utc="2026-06-15T08:00:00+00:00", ins=5)
    # outside the recent(days=14) window relative to the dataset's max date (2026-06-15)
    _insert_commit(conn, "o1", "r_a", "dan@freepdx.com", "2026-01-01",
                    subject="pA: ancient work", authored_utc="2026-01-01T00:00:00+00:00", ins=1)

    _insert_ticket(conn, "T1", "pA", "Widget dashboard redesign", completed_utc=None)
    _insert_ticket(conn, "T2", "pA", "Old widget cleanup", completed_utc="2026-05-01T00:00:00+00:00")
    _insert_ticket(conn, "T3", "pB", "pB misc ticket", completed_utc=None)
    conn.commit()
    return conn


# ------------------------------------------------------------------------------ recent()


def test_recent_ranks_by_active_days_commits_churn(tmp_path):
    conn = _fixture_recent(tmp_path)
    rows = query.recent(conn, days=14)
    assert [r["project_slug"] for r in rows] == ["pA", "pB"]  # pA: 4 active days beats pB's 1
    pa = rows[0]
    assert pa["active_days"] == 4
    assert pa["commits"] == 6
    assert pa["churn"] == 67  # sum(insertions+deletions) over c1..c6: 25+3+12+11+1+15
    pb = rows[1]
    assert pb["active_days"] == 1
    assert pb["commits"] == 1


def test_recent_excludes_commits_outside_window(tmp_path):
    conn = _fixture_recent(tmp_path)
    rows = query.recent(conn, days=14)
    pa = next(r for r in rows if r["project_slug"] == "pA")
    # o1 (2026-01-01) is outside [2026-06-02, 2026-06-15] and must not be counted
    assert pa["commits"] == 6


def test_recent_top_subjects_most_recent_first(tmp_path):
    conn = _fixture_recent(tmp_path)
    rows = query.recent(conn, days=14)
    pa = next(r for r in rows if r["project_slug"] == "pA")
    assert pa["top_subjects"] == [
        "pA: finish widget feature", "pA: docs update", "pA: refactor widget code",
    ]


def test_recent_open_tickets_count(tmp_path):
    conn = _fixture_recent(tmp_path)
    rows = query.recent(conn, days=14)
    by_slug = {r["project_slug"]: r for r in rows}
    assert by_slug["pA"]["open_tickets"] == 1  # T1 open, T2 completed
    assert by_slug["pB"]["open_tickets"] == 1  # T3 open


def test_recent_narrow_window_excludes_older_project(tmp_path):
    conn = _fixture_recent(tmp_path)
    rows = query.recent(conn, days=1)  # window is just the dataset's max date, 2026-06-15
    assert [r["project_slug"] for r in rows] == ["pB"]


def test_recent_empty_db_returns_empty_list(tmp_path):
    conn = dbmod.connect(tmp_path / "empty.db")
    dbmod.apply_migrations(conn)
    assert query.recent(conn) == []


def _fixture_recent_author(tmp_path):
    """A collaborator (non-primary, never seeded is_primary=1) alongside Dan in the same
    project, plus a collaborator merge commit and one in an excluded repo - proves the generic
    author!='dan' branch of _author_base_sql (v_active_commits, migration 0003) both
    substring-matches email/name AND still applies the SAME is_merge/is_excluded hygiene
    v_dan_commits applies for the primary-author case, closing the zero-coverage gap flagged
    in the Phase 3 audit.
    """
    conn = dbmod.connect(tmp_path / "recent_author.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO repos(repo_id, project_slug, is_excluded) VALUES ('r_a','pA',0), ('r_x','pX',1);
        """
    )
    _insert_commit(conn, "e1", "r_a", "collaborator@example.com", "2026-06-10",
                    subject="pA: collaborator feature", authored_utc="2026-06-10T09:00:00+00:00",
                    ins=4, name="Alex Collaborator")
    _insert_commit(conn, "e2", "r_a", "collaborator@example.com", "2026-06-11",
                    subject="pA: collaborator merge", authored_utc="2026-06-11T09:00:00+00:00",
                    is_merge=1, ins=4, name="Alex Collaborator")  # merge - must be excluded
    _insert_commit(conn, "e3", "r_x", "collaborator@example.com", "2026-06-11",
                    subject="pX: collaborator excluded-repo", authored_utc="2026-06-11T10:00:00+00:00",
                    ins=4, name="Alex Collaborator")  # excluded repo - must be excluded
    _insert_commit(conn, "d1", "r_a", "dan@freepdx.com", "2026-06-10",
                    subject="pA: dan work", authored_utc="2026-06-10T11:00:00+00:00",
                    ins=4, name="Dan")
    conn.commit()
    return conn


def test_recent_author_substring_matches_email(tmp_path):
    conn = _fixture_recent_author(tmp_path)
    rows = query.recent(conn, days=14, author="collaborator@example")
    assert [r["project_slug"] for r in rows] == ["pA"]
    assert rows[0]["commits"] == 1  # only e1 - the merge and excluded-repo commits drop out
    assert rows[0]["top_subjects"] == ["pA: collaborator feature"]


def test_recent_author_substring_matches_name_case_insensitive(tmp_path):
    conn = _fixture_recent_author(tmp_path)
    rows = query.recent(conn, days=14, author="COLLABORATOR")
    assert [r["project_slug"] for r in rows] == ["pA"]
    assert rows[0]["commits"] == 1


def test_recent_author_does_not_pick_up_other_authors(tmp_path):
    conn = _fixture_recent_author(tmp_path)
    rows = query.recent(conn, days=14, author="collaborator")
    assert rows[0]["commits"] == 1  # dan's d1 not counted despite same project/window


def test_recent_author_no_match_returns_empty(tmp_path):
    conn = _fixture_recent_author(tmp_path)
    assert query.recent(conn, days=14, author="nobody-with-this-name") == []


# ----------------------------------------------------------------------------- project()


def test_project_day_bucket_math(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.project(conn, "pA", by="day")
    by_bucket = {b["bucket"]: b for b in result["buckets"]}
    assert by_bucket["2026-02-02"]["commits"] == 2
    assert by_bucket["2026-02-02"]["churn"] == 10
    assert by_bucket["2026-02-02"]["active_days"] == 1
    assert by_bucket["2026-02-09"]["commits"] == 1
    assert by_bucket["2026-02-09"]["churn"] == 3


def test_project_week_bucket_math(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.project(conn, "pA", by="week")
    by_bucket = {b["bucket"]: b for b in result["buckets"]}
    assert by_bucket["2026-W06"] == {
        "bucket": "2026-W06", "commits": 3, "churn": 15, "active_days": 2, "hours": None,
    }
    assert by_bucket["2026-W07"] == {
        "bucket": "2026-W07", "commits": 4, "churn": 13, "active_days": 3, "hours": None,
    }


def test_project_month_bucket_hours_matches_v_hours(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.project(conn, "pA", by="month")
    by_bucket = {b["bucket"]: b for b in result["buckets"]}
    feb = by_bucket["2026-02"]
    assert feb["commits"] == 7
    assert feb["churn"] == 28
    assert feb["active_days"] == 5
    expected_hours = conn.execute(
        "SELECT hours FROM v_hours WHERE project_slug='pA' AND month='2026-02'"
    ).fetchone()[0]
    assert feb["hours"] == expected_hours  # project() must read v_hours, never re-derive it


def test_project_tickets_and_machines(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.project(conn, "pA", by="month")
    ticket_ids = {t["id"] for t in result["tickets"]}
    assert ticket_ids == {"T1", "T2"}  # T3 belongs to pB, must not appear
    assert result["machines"] == ["dev-mac", "dev-windows"]


def test_project_since_until_filters_buckets(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.project(conn, "pA", by="day", since="2026-02-09", until="2026-02-10")
    labels = {b["bucket"] for b in result["buckets"]}
    assert labels == {"2026-02-09", "2026-02-10"}


def test_project_rejects_unknown_bucket_unit(tmp_path):
    conn = _fixture_bucket(tmp_path)
    try:
        query.project(conn, "pA", by="fortnight")
        assert False, "expected ValueError"
    except ValueError:
        pass


# ------------------------------------------------------------------------- simultaneous()


def test_simultaneous_month_shares(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.simultaneous(conn, by="month")
    feb = next(b for b in result["buckets"] if b["bucket"] == "2026-02")
    assert feb["total_commits"] == 10  # pA 7 + pB 3
    shares = {p["project_slug"]: p["share"] for p in feb["projects"]}
    assert abs(shares["pA"] - 0.7) < 1e-9
    assert abs(shares["pB"] - 0.3) < 1e-9


def test_simultaneous_week_shares(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.simultaneous(conn, by="week")
    by_bucket = {b["bucket"]: b for b in result["buckets"]}
    w6, w7 = by_bucket["2026-W06"], by_bucket["2026-W07"]
    assert w6["total_commits"] == 4  # pA 3 + pB 1
    assert w7["total_commits"] == 6  # pA 4 + pB 2
    shares6 = {p["project_slug"]: p["share"] for p in w6["projects"]}
    assert abs(shares6["pA"] - 0.75) < 1e-9
    assert abs(shares6["pB"] - 0.25) < 1e-9


def test_simultaneous_cooccurrence_matches_view_when_unfiltered(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.simultaneous(conn, by="week")
    view_rows = {
        (r["project_a"], r["project_b"]): r["shared_active_days"]
        for r in conn.execute(
            "SELECT project_a, project_b, shared_active_days FROM v_cooccurrence"
        ).fetchall()
    }
    result_rows = {(r["project_a"], r["project_b"]): r["shared_active_days"] for r in result["cooccurrence"]}
    assert result_rows == view_rows
    assert result_rows[("pA", "pB")] == 1  # only 2026-02-02 is a shared active day


def test_simultaneous_cooccurrence_filtered_by_window(tmp_path):
    conn = _fixture_bucket(tmp_path)
    whole_month = query.simultaneous(conn, by="week", since="2026-02-01", until="2026-02-28")
    whole_rows = {(r["project_a"], r["project_b"]): r["shared_active_days"] for r in whole_month["cooccurrence"]}
    assert whole_rows[("pA", "pB")] == 1

    # narrowing the window to exclude 2026-02-02 drops the only shared day entirely
    narrow = query.simultaneous(conn, by="week", since="2026-02-03", until="2026-02-28")
    narrow_rows = {(r["project_a"], r["project_b"]): r["shared_active_days"] for r in narrow["cooccurrence"]}
    assert ("pA", "pB") not in narrow_rows


# -------------------------------------------------------------------------------- hours()


def test_hours_by_month_reconciles_to_month_total(tmp_path):
    conn = _fixture_bucket(tmp_path)
    rows = query.hours(conn, by="month")
    feb_rows = [r for r in rows if r["month"] == "2026-02"]
    total = sum(r["hours"] for r in feb_rows)
    assert abs(total - 60.0) < 1e-9  # 6 month_active_days (union of pA+pB dates) * factor 10.0


def test_hours_by_month_project_filter(tmp_path):
    conn = _fixture_bucket(tmp_path)
    rows = query.hours(conn, by="month", project="pA")
    assert {r["project_slug"] for r in rows} == {"pA"}


def test_hours_by_project_rollup_reconciles(tmp_path):
    conn = _fixture_bucket(tmp_path)
    rows = query.hours(conn, by="project")
    by_slug = {r["project_slug"]: r for r in rows}
    assert abs(by_slug["pA"]["hours"] + by_slug["pB"]["hours"] - 60.0) < 1e-9


def test_hours_rejects_unknown_by(tmp_path):
    conn = _fixture_bucket(tmp_path)
    try:
        query.hours(conn, by="year")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_hours_factors_reads_config(tmp_path):
    conn = _fixture_bucket(tmp_path)
    assert query.hours_factors(conn) == [{"month": "2026-02", "factor": 10.0}]


# ------------------------------------------------------------------- hours_window() (6.7)


def test_hours_window_no_dates_equals_v_hours_row_for_row(tmp_path):
    """AC #2 regression guard: whole-history call == v_hours EXACTLY (ratio 1.0, unscaled)."""
    conn = _fixture_bucket(tmp_path)
    canonical = query.hours(conn, by="month")
    result = query.hours_window(conn)  # no dates, no projects
    got = [(r["month"], r["project_slug"], r["hours"]) for r in result["rows"]]
    want = [(r["month"], r["project_slug"], r["hours"]) for r in canonical]
    assert got == want  # exact float equality - ratio is exactly 1.0, short-circuited unscaled


def test_hours_window_whole_month_reconciles_to_v_hours(tmp_path):
    """AC #3: a whole-month-aligned window reconciles to v_hours (ratio 1.0)."""
    conn = _fixture_bucket(tmp_path)
    result = query.hours_window(conn, since="2026-02-01", until="2026-02-28")
    assert abs(result["total"] - 60.0) < 1e-9  # 6 mapped active days * factor 10.0
    canonical = {(r["month"], r["project_slug"]): r["hours"] for r in query.hours(conn, by="month")}
    for r in result["rows"]:
        assert abs(r["hours"] - canonical[(r["month"], r["project_slug"])]) < 1e-9


def test_hours_window_partial_month_prorates_by_active_days(tmp_path):
    """AC #3: partial month prorates by active-days-in-window / month-active-days.

    Feb mapped active days = {02-02,02-03,02-09,02-10,02-11,02-15}=6; days<=02-10 = 4.
    So ratio=4/6, month total = 60.0*4/6 = 40.0, every project slice scaled by 4/6.
    """
    conn = _fixture_bucket(tmp_path)
    result = query.hours_window(conn, since="2026-02-01", until="2026-02-10")
    assert abs(result["total"] - 40.0) < 1e-9
    feb = next(m for m in result["by_month"] if m["month"] == "2026-02")
    assert abs(feb["hours"] - 40.0) < 1e-9
    canonical = {(r["month"], r["project_slug"]): r["hours"] for r in query.hours(conn, by="month")}
    for r in result["rows"]:
        expected = canonical[(r["month"], r["project_slug"])] * 4 / 6
        assert abs(r["hours"] - expected) < 1e-9


def test_hours_window_project_filter_yields_group_total(tmp_path):
    """AC #5: summing a resolve_projects() subset yields that theme/group's effort total."""
    conn = _fixture_bucket(tmp_path)
    pa_only = query.hours_window(conn, projects=["pA"])
    pa_vhours = sum(r["hours"] for r in query.hours(conn, by="month") if r["project_slug"] == "pA")
    assert abs(pa_only["total"] - pa_vhours) < 1e-9  # == sum of pA's v_hours rows
    # ...and equals the pA-only subset of the unfiltered windowed result
    full = query.hours_window(conn)
    pa_subset = sum(r["hours"] for r in full["rows"] if r["project_slug"] == "pA")
    assert abs(pa_only["total"] - pa_subset) < 1e-9
    assert {r["project_slug"] for r in pa_only["rows"]} == {"pA"}


def test_hours_window_project_filter_does_not_change_ratio(tmp_path):
    """The proration ratio is computed over the FULL mapped set, not the `projects` subset:
    pA's partial-window slice must be identical whether or not pB is also selected."""
    conn = _fixture_bucket(tmp_path)
    both = query.hours_window(conn, since="2026-02-01", until="2026-02-10")
    pa_from_both = sum(r["hours"] for r in both["rows"] if r["project_slug"] == "pA")
    pa_alone = query.hours_window(conn, since="2026-02-01", until="2026-02-10", projects=["pA"])
    assert abs(pa_alone["total"] - pa_from_both) < 1e-9  # denominator unchanged by the filter


def test_hours_window_month_outside_window_dropped(tmp_path):
    """AC #3: a month entirely outside the window (ratio 0) drops all its rows."""
    conn = _fixture_bucket(tmp_path)
    result = query.hours_window(conn, since="2026-03-01", until="2026-03-31")
    assert result["rows"] == []
    assert result["total"] == 0.0
    assert result["by_month"] == []
    assert result["cumulative"] == []


def test_hours_window_cumulative_and_by_project_shape(tmp_path):
    conn = _fixture_bucket(tmp_path)
    result = query.hours_window(conn)
    # single month in the fixture: cumulative's last running total == grand total
    assert abs(result["cumulative"][-1]["cumulative_hours"] - result["total"]) < 1e-9
    # by_project is ordered by hours desc and sums to the total
    hrs = [p["hours"] for p in result["by_project"]]
    assert hrs == sorted(hrs, reverse=True)
    assert abs(sum(hrs) - result["total"]) < 1e-9


def test_hours_window_since_after_until_raises(tmp_path):
    conn = _fixture_bucket(tmp_path)
    try:
        query.hours_window(conn, since="2026-02-10", until="2026-02-01")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_hours_window_leaves_canonical_hours_untouched(tmp_path):
    """AC #4: the canonical v_hours / oracle path is untouched by any hours_window call."""
    conn = _fixture_bucket(tmp_path)
    before = query.hours(conn, by="month")
    query.hours_window(conn, since="2026-02-01", until="2026-02-10", projects=["pA"])
    after = query.hours(conn, by="month")
    assert before == after


# ----------------------------------------------------------------------------- timeline()


def test_timeline_rows_span_window(tmp_path):
    conn = _fixture_bucket(tmp_path)
    rows = query.timeline(conn, since="2026-02-01", until="2026-02-05")
    buckets = {(r["project_slug"], r["bucket"]) for r in rows}
    assert ("pA", "2026-02-02") in buckets
    assert ("pA", "2026-02-09") not in buckets  # outside the requested window
    assert ("pX", "2026-02-10") not in buckets  # excluded repo never appears


def test_timeline_unbounded_includes_everything(tmp_path):
    conn = _fixture_bucket(tmp_path)
    rows = query.timeline(conn)
    buckets = {(r["project_slug"], r["bucket"]) for r in rows}
    assert ("pA", "2026-02-11") in buckets
    assert ("pB", "2026-02-15") in buckets


# ------------------------------------------------------------------------------- search()


def test_search_matches_commits_and_tickets(tmp_path):
    conn = _fixture_recent(tmp_path)
    result = query.search(conn, "widget")
    commit_shas = {c["sha"] for c in result["commits"]}
    assert commit_shas == {"c1", "c3", "c4", "c6"}
    ticket_ids = {t["id"] for t in result["tickets"]}
    assert ticket_ids == {"T1", "T2"}


def test_search_is_case_insensitive(tmp_path):
    conn = _fixture_recent(tmp_path)
    result = query.search(conn, "WIDGET")
    assert len(result["commits"]) == 4
    assert len(result["tickets"]) == 2


def test_search_no_match_returns_empty_lists(tmp_path):
    conn = _fixture_recent(tmp_path)
    result = query.search(conn, "nonexistent-zzz")
    assert result == {"commits": [], "tickets": []}


# ------------------------------------------------------------------------------ narrate()


def test_narrate_is_a_deferred_stub():
    assert query.narrate({"anything": 1}) is None
    assert query.narrate(None) is None


# ----------------------------------------------- groups() / resolve_projects()


def _fixture_seeded(tmp_path):
    """A db seeded from the real worklog.toml, so projects/report_groups reflect the
    live registry the grouping accessors resolve against."""
    conn = dbmod.connect(tmp_path / "seeded.db")
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, configmod.load())
    return conn


def test_groups_returns_ordinal_ordered_members(tmp_path):
    conn = _fixture_seeded(tmp_path)
    result = query.groups(conn)
    by_slug = {g["group_slug"]: g["members"] for g in result}
    # groups themselves ordered by group_slug
    assert [g["group_slug"] for g in result] == sorted(by_slug)
    # members ordered by ordinal (registry order), not alphabetically
    assert by_slug["rejog-bear-witness"] == [
        "rejog-ios", "rejog-core", "rejog-lending", "bear-witness-safety-blast",
    ]


def test_resolve_projects_group(tmp_path):
    conn = _fixture_seeded(tmp_path)
    assert query.resolve_projects(conn, group="rejog-bear-witness") == [
        "rejog-ios", "rejog-core", "rejog-lending", "bear-witness-safety-blast",
    ]


def test_resolve_projects_projects_dedupes_preserving_order(tmp_path):
    conn = _fixture_seeded(tmp_path)
    assert query.resolve_projects(conn, projects=["latticeflow", "latticeflow"]) == ["latticeflow"]
    assert query.resolve_projects(conn, projects=["worklog", "latticeflow", "worklog"]) == [
        "worklog", "latticeflow",
    ]


def test_resolve_projects_family(tmp_path):
    conn = _fixture_seeded(tmp_path)
    got = query.resolve_projects(conn, family="rejog")
    assert got == sorted(got)  # family axis is ORDER BY project_slug
    assert set(got) == {
        "rejog-ios", "rejog-core", "rejog-lending", "bear-witness-safety-blast",
    }


def test_resolve_projects_all_none_returns_all_sorted(tmp_path):
    conn = _fixture_seeded(tmp_path)
    got = query.resolve_projects(conn)
    all_slugs = [r[0] for r in conn.execute(
        "SELECT project_slug FROM projects ORDER BY project_slug")]
    assert got == all_slugs
    assert "worklog" in got and "rejog-ios" in got


def test_resolve_projects_unknown_group_raises(tmp_path):
    conn = _fixture_seeded(tmp_path)
    try:
        query.resolve_projects(conn, group="no-such-group")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_resolve_projects_unknown_slug_raises(tmp_path):
    conn = _fixture_seeded(tmp_path)
    try:
        query.resolve_projects(conn, projects=["latticeflow", "no-such-project"])
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_resolve_projects_unknown_family_raises(tmp_path):
    conn = _fixture_seeded(tmp_path)
    try:
        query.resolve_projects(conn, family="no-such-family")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_resolve_projects_two_axes_raises(tmp_path):
    conn = _fixture_seeded(tmp_path)
    try:
        query.resolve_projects(conn, group="rejog-bear-witness", family="rejog")
        assert False, "expected ValueError"
    except ValueError:
        pass


# ------------------------------------------------------------ churn_by_area() (ticket 51)

def _fixture_churn(tmp_path):
    """commit_files over pA/pB (+ an excluded repo + a merge) for churn_by_area dir/lang tests.

    v_dan_commits carries a1/a2 (pA) and b1 (pB) only: x1's repo is excluded and m1 is a merge,
    so their commit_files rows must never surface. a2 is 2026-03-10 (outside a Feb window).
    """
    conn = dbmod.connect(tmp_path / "churn.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO repos(repo_id, project_slug, is_excluded) VALUES
          ('r_a','pA',0), ('r_b','pB',0), ('r_x','pX',1);
        """
    )
    _insert_commit(conn, "a1", "r_a", "dan@freepdx.com", "2026-02-10")
    _insert_commit(conn, "a2", "r_a", "dan@freepdx.com", "2026-03-10")
    _insert_commit(conn, "b1", "r_b", "dan@freepdx.com", "2026-02-15")
    _insert_commit(conn, "x1", "r_x", "dan@freepdx.com", "2026-02-12")            # excluded repo
    _insert_commit(conn, "m1", "r_a", "dan@freepdx.com", "2026-02-11", is_merge=1)  # merge
    conn.executemany(
        "INSERT INTO commit_files(sha, path, insertions, deletions, lang) VALUES (?,?,?,?,?)",
        [
            ("a1", "src/app.py", 10, 2, "Python"),
            ("a1", "src/util.py", 5, 0, "Python"),
            ("a1", "README.md", 3, 1, "Markdown"),
            ("a1", "scripts/build", 6, 0, None),          # ext-less -> lang NULL -> "(unknown)"
            ("a2", "docs/design.md", 8, 0, "Markdown"),   # 2026-03-10, out of a Feb window
            ("b1", "web/index.js", 4, 4, "JavaScript"),   # pB
            ("x1", "secret/leak.py", 99, 99, "Python"),   # excluded repo -> must never appear
            ("m1", "merge/thing.py", 7, 7, "Python"),     # merge commit -> must never appear
        ],
    )
    conn.commit()
    return conn


def test_churn_by_area_by_dir(tmp_path):
    conn = _fixture_churn(tmp_path)
    rows = query.churn_by_area(conn, by="dir")
    by_area = {r["area"]: r for r in rows}
    # top-level dir buckets; excluded-repo (secret) + merge (merge) commit_files excluded.
    assert set(by_area) == {"src", "docs", "web", "scripts", "(root)"}
    assert (by_area["src"]["insertions"], by_area["src"]["deletions"],
            by_area["src"]["churn"], by_area["src"]["files"]) == (15, 2, 17, 2)
    assert by_area["(root)"]["churn"] == 4        # README.md at repo root buckets under "(root)"
    assert by_area["scripts"]["churn"] == 6
    assert "secret" not in by_area and "merge" not in by_area
    # sorted by churn DESC then area ASC: src(17) > docs(8)==web(8) [area asc] > scripts(6) > (root)(4)
    assert [r["area"] for r in rows] == ["src", "docs", "web", "scripts", "(root)"]


def test_churn_by_area_by_lang(tmp_path):
    conn = _fixture_churn(tmp_path)
    rows = query.churn_by_area(conn, by="lang")
    langs = {r["area"]: r for r in rows}
    assert langs["Python"]["churn"] == 17 and langs["Python"]["files"] == 2  # a1's two .py only
    assert langs["Markdown"]["churn"] == 12 and langs["Markdown"]["files"] == 2
    assert langs["JavaScript"]["churn"] == 8
    assert langs["(unknown)"]["churn"] == 6   # NULL lang maps to the stable "(unknown)" label
    assert [r["area"] for r in rows] == ["Python", "Markdown", "JavaScript", "(unknown)"]


def test_churn_by_area_honors_window(tmp_path):
    conn = _fixture_churn(tmp_path)
    feb = {r["area"]: r for r in
           query.churn_by_area(conn, since="2026-02-01", until="2026-02-28", by="dir")}
    assert "docs" not in feb            # a2 (2026-03-10) excluded by `until`
    assert feb["src"]["churn"] == 17    # a1 (Feb) still in window
    assert feb["web"]["churn"] == 8     # b1 (Feb) still in window


def test_churn_by_area_honors_projects_filter(tmp_path):
    conn = _fixture_churn(tmp_path)
    pa = {r["area"]: r for r in query.churn_by_area(conn, projects=["pA"], by="dir")}
    assert "web" not in pa              # web/index.js belongs to pB, filtered out
    assert set(pa) == {"src", "docs", "scripts", "(root)"}


def test_churn_by_area_unknown_by_raises(tmp_path):
    conn = _fixture_churn(tmp_path)
    try:
        query.churn_by_area(conn, by="file")
        assert False, "expected ValueError"
    except ValueError:
        pass
