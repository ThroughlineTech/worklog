"""6.8 - report slice assembler (worklog/report.py build_slice).

Fixture built directly via SQL in the style of tests/test_query.py's _fixture_bucket: apply
migrations, hand-insert projects metadata + repos + commits (WITH body) + repo_files (doc +
manifest + source + an excluded-repo file that must NOT surface) + plane_tickets (WITH
description) + plane_comments + github_prs/issues (WITH body) + github_tags, plus a config
hours factor. The assertions prove (a) the deterministic numbers match the query core exactly,
(b) the ranked corpus text is present, (c) every selection axis resolves, and (d) a
single-project slice reports a size estimate.
"""

from worklog import db as dbmod
from worklog import query
from worklog import report


def _insert_commit(conn, sha, repo, date_local, subject="", body="", authored_utc=None,
                   is_merge=0, ins=1, dele=0, machines=(), email="dan@freepdx.com"):
    authored_utc = authored_utc or (date_local + "T12:00:00+00:00")
    conn.execute(
        "INSERT INTO commits(sha, repo_id, author_email, author_name, authored_date_local, "
        "authored_utc, subject, body, is_merge, insertions, deletions) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (sha, repo, email, "Dan", date_local, authored_utc, subject, body, is_merge, ins, dele),
    )
    for m in machines:
        conn.execute("INSERT INTO commit_machines(sha, machine) VALUES (?,?)", (sha, m))


def _fixture(tmp_path):
    """pA (2 repos: r_a active + r_a_ex excluded) and pB, over Feb 2026.

    Commits: pA on 02-02/02-03/02-10, pB on 02-02/02-15 (one commit each), all WITH body.
    repo_files on r_a: README.md (doc) + pyproject.toml (manifest) + app/main.py (source);
    r_a_ex carries leak.py that must never appear. Tickets/comments/PRs/issues/tags on pA.
    hours_factor.2026-02 = 10.0; mapped active days (union) = {02-02,02-03,02-10,02-15} = 4.
    """
    conn = dbmod.connect(tmp_path / "report.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO projects(project_slug, display_name, family, description, status, domain) VALUES
          ('pA','Project A','fam1','the A project','active','tooling'),
          ('pB','Project B','fam1','the B project','maintenance','platform');
        INSERT INTO repos(repo_id, project_slug, family, primary_language, canonical_name,
                          github_full_name, is_excluded) VALUES
          ('r_a','pA','fam1','Python','dan/pa-repo','dan/pa-repo',0),
          ('r_a_ex','pA','fam1','Python','dan/pa-fork','dan/pa-fork',1),
          ('r_b','pB','fam1','Swift','dan/pb-repo','dan/pb-repo',0);
        INSERT INTO config(key, value) VALUES ('hours_factor.2026-02','10.0');

        INSERT INTO repo_files(repo_id, path, lang, content, is_doc) VALUES
          ('r_a','README.md','Markdown','pA readme narrative content',1),
          ('r_a','pyproject.toml','TOML','[project]\nname = "pa"',0),
          ('r_a','app/main.py','Python','print("pa source line")',0),
          ('r_a_ex','leak.py','Python','SHOULD NOT APPEAR',0),
          ('r_b','README.md','Markdown','pB readme',1);

        INSERT INTO plane_tickets(id, project, identifier, title, state, project_slug,
                                  description, created_utc, updated_utc, completed_utc) VALUES
          ('T1','pA','PA-1','pA ticket one','Todo','pA','pA ticket body description',
           '2026-02-01T00:00:00+00:00','2026-02-02T00:00:00+00:00',NULL),
          ('T2','pB','PB-1','pB ticket one','Done','pB','pB ticket body description',
           '2026-02-01T00:00:00+00:00','2026-02-02T00:00:00+00:00','2026-02-16T00:00:00+00:00');

        INSERT INTO plane_comments(ticket_id, at_utc, actor, body) VALUES
          ('T1','2026-02-02T09:00:00+00:00','dan','first comment on T1'),
          ('T1','2026-02-03T09:00:00+00:00','dan','second comment on T1');

        INSERT INTO github_prs(id, repo_id, number, title, author, state, body) VALUES
          ('pr1','r_a',1,'pA pull request','dan','merged','pA PR body text');
        INSERT INTO github_issues(id, repo_id, number, title, author, state, body) VALUES
          ('iss1','r_a',2,'pA issue','dan','closed','pA issue body text');
        INSERT INTO github_tags(repo_id, name, target_sha, created_utc, is_release,
                                release_name, release_body, url) VALUES
          ('r_a','v1.0','deadbeef','2026-02-05T00:00:00+00:00',1,'Release 1.0','release notes',NULL);
        """
    )
    _insert_commit(conn, "a1", "r_a", "2026-02-02", subject="pA a1", body="pA body one",
                   authored_utc="2026-02-02T09:00:00+00:00", ins=6, machines=("dev-windows",))
    _insert_commit(conn, "a2", "r_a", "2026-02-03", subject="pA a2", body="pA body two",
                   authored_utc="2026-02-03T09:00:00+00:00", ins=4)
    _insert_commit(conn, "a3", "r_a", "2026-02-10", subject="pA a3", body="pA body three",
                   authored_utc="2026-02-10T09:00:00+00:00", ins=5, machines=("dev-mac",))
    _insert_commit(conn, "b1", "r_b", "2026-02-02", subject="pB b1", body="pB body one",
                   authored_utc="2026-02-02T10:00:00+00:00", ins=4)
    _insert_commit(conn, "b2", "r_b", "2026-02-15", subject="pB b2", body="pB body two",
                   authored_utc="2026-02-15T10:00:00+00:00", ins=3)
    # excluded-repo commit: must never surface in commits/timeline/hours
    _insert_commit(conn, "x1", "r_a_ex", "2026-02-10", subject="fork noise", body="noise",
                   authored_utc="2026-02-10T11:00:00+00:00", ins=99)
    conn.commit()
    return conn


# --------------------------------------------------------- numbers match the query core


def test_hours_equals_hours_window(tmp_path):
    conn = _fixture(tmp_path)
    resolved = query.resolve_projects(conn)  # all -> [pA, pB]
    slice_ = report.build_slice(conn, since="2026-02-01", until="2026-02-28")
    assert slice_["hours"] == query.hours_window(conn, "2026-02-01", "2026-02-28", projects=resolved)


def test_headline_matches_direct_count(tmp_path):
    conn = _fixture(tmp_path)
    slice_ = report.build_slice(conn)
    tl = query.timeline(conn)  # unfiltered == all projects here
    assert slice_["headline"]["commits"] == sum(r["commits"] for r in tl)
    assert slice_["headline"]["active_days"] == len({r["bucket"] for r in tl})
    assert slice_["headline"]["hours"] == query.hours_window(conn)["total"]
    # spot values: 5 mapped commits (excluded x1 dropped), 4 distinct active days
    assert slice_["headline"]["commits"] == 5
    assert slice_["headline"]["active_days"] == 4


def test_timeline_and_cooccurrence_match_query_filtered(tmp_path):
    conn = _fixture(tmp_path)
    resolved = set(query.resolve_projects(conn, projects=["pA"]))
    slice_ = report.build_slice(conn, projects=["pA"])
    want_tl = [r for r in query.timeline(conn) if r["project_slug"] in resolved]
    assert slice_["timeline"] == want_tl
    want_cc = [
        c for c in query.simultaneous(conn)["cooccurrence"]
        if c["project_a"] in resolved and c["project_b"] in resolved
    ]
    assert slice_["cooccurrence"] == want_cc
    # pA alone has no co-occurring partner within the selection
    assert slice_["cooccurrence"] == []


def test_cooccurrence_present_for_full_selection(tmp_path):
    conn = _fixture(tmp_path)
    slice_ = report.build_slice(conn)
    pairs = {(c["project_a"], c["project_b"]): c["shared_active_days"] for c in slice_["cooccurrence"]}
    assert pairs.get(("pA", "pB")) == 1  # only 2026-02-02 is a shared active day


# ----------------------------------------------------------------- corpus is present


def test_commits_carry_body_recent_first(tmp_path):
    conn = _fixture(tmp_path)
    pa = _project(report.build_slice(conn), "pA")
    assert [c["sha"] for c in pa["commits"]] == ["a3", "a2", "a1"]  # most-recent-first
    assert all("body" in c and c["body"] for c in pa["commits"])
    assert pa["commits"][0]["body"] == "pA body three"


def test_repo_files_ranked_doc_first_excluded_absent(tmp_path):
    conn = _fixture(tmp_path)
    pa = _project(report.build_slice(conn), "pA")
    paths = [f["path"] for f in pa["repo_files"]]
    # doc -> manifest -> source ordering; excluded repo's leak.py absent
    assert paths == ["README.md", "pyproject.toml", "app/main.py"]
    assert "leak.py" not in paths
    assert pa["repo_files"][0]["is_doc"]  # first row is the doc
    assert any(f["content"] == "pA readme narrative content" for f in pa["repo_files"])


def test_tickets_carry_description_and_comments(tmp_path):
    conn = _fixture(tmp_path)
    pa = _project(report.build_slice(conn), "pA")
    assert len(pa["tickets"]) == 1
    t1 = pa["tickets"][0]
    assert t1["description"] == "pA ticket body description"
    assert [c["body"] for c in t1["comments"]] == ["first comment on T1", "second comment on T1"]


def test_prs_issues_and_tags_present(tmp_path):
    conn = _fixture(tmp_path)
    pa = _project(report.build_slice(conn), "pA")
    assert pa["prs"] and pa["prs"][0]["body"] == "pA PR body text"
    assert pa["issues"] and pa["issues"][0]["body"] == "pA issue body text"
    assert pa["tags"] and pa["tags"][0]["name"] == "v1.0"
    assert pa["tags"][0]["release_name"] == "Release 1.0"


def test_metadata_machines_languages(tmp_path):
    conn = _fixture(tmp_path)
    pa = _project(report.build_slice(conn), "pA")
    assert pa["display_name"] == "Project A"
    assert pa["domain"] == "tooling"
    assert pa["status"] == "active"
    assert pa["family"] == "fam1"
    assert pa["machines"] == ["dev-windows", "dev-mac"]
    assert pa["languages"] == ["Python"]  # excluded r_a_ex does not add a language


def test_cross_reference_dirs_and_hours(tmp_path):
    conn = _fixture(tmp_path)
    slice_ = report.build_slice(conn)
    xref = {x["project_slug"]: x for x in slice_["cross_reference"]}
    assert xref["pA"]["dirs"] == ["dan/pa-repo"]  # excluded fork repo not listed
    assert xref["pA"]["domain"] == "tooling"
    # cross-ref hours match the per-project windowed hours
    pa = _project(slice_, "pA")
    assert xref["pA"]["hours"] == pa["hours"]


# ---------------------------------------------------------------- selection axes


def test_selection_all_none_returns_all(tmp_path):
    conn = _fixture(tmp_path)
    slice_ = report.build_slice(conn)
    assert [p["project_slug"] for p in slice_["projects"]] == ["pA", "pB"]
    assert slice_["selection"]["resolved"] == ["pA", "pB"]


def test_selection_projects_axis(tmp_path):
    conn = _fixture(tmp_path)
    slice_ = report.build_slice(conn, projects=["pB"])
    assert [p["project_slug"] for p in slice_["projects"]] == ["pB"]


def test_selection_family_axis(tmp_path):
    conn = _fixture(tmp_path)
    slice_ = report.build_slice(conn, family="fam1")
    assert [p["project_slug"] for p in slice_["projects"]] == ["pA", "pB"]


def test_selection_group_axis_preserves_ordinal_order(tmp_path):
    conn = _fixture(tmp_path)
    # group members inserted out of alpha order to prove ordinal (registry) ordering wins
    conn.executescript(
        "INSERT INTO report_groups(group_slug, project_slug, ordinal) VALUES "
        "('g1','pB',0), ('g1','pA',1);"
    )
    conn.commit()
    slice_ = report.build_slice(conn, group="g1")
    assert [p["project_slug"] for p in slice_["projects"]] == ["pB", "pA"]


def test_unknown_selection_raises(tmp_path):
    conn = _fixture(tmp_path)
    for kwargs in ({"group": "nope"}, {"projects": ["nope"]}, {"family": "nope"}):
        try:
            report.build_slice(conn, **kwargs)
            assert False, f"expected ValueError for {kwargs}"
        except ValueError:
            pass


# ------------------------------------------------- single-project slice + size estimate


def test_single_project_slice_and_size(tmp_path):
    conn = _fixture(tmp_path)
    slice_ = report.build_slice(conn, projects=["pA"])
    assert len(slice_["projects"]) == 1
    pa = slice_["projects"][0]
    assert pa["project_slug"] == "pA"
    size = pa["size"]
    assert size["chars"] > 0
    assert size["est_tokens"] == size["chars"] // 4


# --------------------------------------------------------------------- window scoping


def test_partial_window_scopes_commits_timeline_hours(tmp_path):
    conn = _fixture(tmp_path)
    full = report.build_slice(conn)
    part = report.build_slice(conn, since="2026-02-01", until="2026-02-05")
    # full: 5 commits / 4 active days / 40h; partial [.., 02-05]: 3 commits / 2 days / 20h
    assert full["headline"]["commits"] == 5
    assert part["headline"]["commits"] == 3
    assert full["headline"]["active_days"] == 4
    assert part["headline"]["active_days"] == 2
    assert abs(full["headline"]["hours"] - 40.0) < 1e-9
    assert abs(part["headline"]["hours"] - 20.0) < 1e-9
    # per-project commits narrow too: pA keeps a1(02-02)+a2(02-03), drops a3(02-10)
    pa = _project(part, "pA")
    assert {c["sha"] for c in pa["commits"]} == {"a1", "a2"}


# ------------------------------------------------------------------------- helper


def _project(slice_, slug):
    return next(p for p in slice_["projects"] if p["project_slug"] == slug)
