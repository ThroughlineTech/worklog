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


# -------------------------------------------------- Phase 7 (ticket 49): hygiene + ranking + dedupe


def test_repo_file_doc_value_ranking(tmp_path):
    """Within the doc tier, docs rank by VALUE (ticket 49), not alphabetically: README first,
    architecture/design before other docs, AGENTS/CLAUDE demoted below README+docs/, CHANGELOG
    last; source still ranks after every doc."""
    conn = dbmod.connect(tmp_path / "rank.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO projects(project_slug, display_name) VALUES ('pR','Rank Project');
        INSERT INTO repos(repo_id, project_slug, is_excluded) VALUES ('r_r','pR',0);
        INSERT INTO repo_files(repo_id, path, lang, content, is_doc) VALUES
          ('r_r','AGENTS.md','Markdown','agent operating instructions',1),
          ('r_r','README.md','Markdown','the readme',1),
          ('r_r','docs/architecture.md','Markdown','architecture doc',1),
          ('r_r','docs/notes.md','Markdown','misc docs note',1),
          ('r_r','CHANGELOG.md','Markdown','change history',1),
          ('r_r','src/app.py','Python','print(1)',0);
        """
    )
    conn.commit()
    pr = _project(report.build_slice(conn, projects=["pR"]), "pR")
    paths = [f["path"] for f in pr["repo_files"]]
    docs = [p for p, f in zip(paths, pr["repo_files"]) if f["is_doc"]]
    assert docs[0] == "README.md"                                       # README front door
    assert docs.index("docs/architecture.md") < docs.index("docs/notes.md")  # arch before generic
    assert docs.index("docs/notes.md") < docs.index("AGENTS.md")        # AGENTS after docs/
    assert docs.index("README.md") < docs.index("AGENTS.md")            # README before AGENTS
    assert docs[-1] == "CHANGELOG.md"                                   # changelog last within docs
    assert paths[-1] == "src/app.py"                                    # source after every doc


def test_tradetrack2_regression_purge_and_ranking(tmp_path):
    """The TradeTrack2 case: committed .build/sessions logs must NOT starve the corpus. Migration
    0007 purges already-harvested .build rows, and the ranked corpus then starts with README/docs
    content, contains no .build files, and README precedes AGENTS.md."""
    conn = dbmod.connect(tmp_path / "tt2.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO projects(project_slug, display_name) VALUES ('tt2','TradeTrack2');
        INSERT INTO repos(repo_id, project_slug, is_excluded) VALUES ('r_tt2','tt2',0);
        INSERT INTO repo_files(repo_id, path, lang, content, is_doc) VALUES
          ('r_tt2','README.md','Markdown','the real readme',1),
          ('r_tt2','AGENTS.md','Markdown','agent operating instructions',1),
          ('r_tt2','.build/sessions/cancel-reason.txt','Text','cancelled: reason',1),
          ('r_tt2','.build/sessions/parse-error.txt','Text','parse error log',1),
          ('r_tt2','sub/.build/sessions/nested.txt','Text','nested junk',1);
        """
    )
    conn.commit()

    # Simulate a live db that harvested .build rows under an earlier migration: rewind the 0007
    # marker and re-run the runner so 0007's DELETE fires against those rows (the real deploy path).
    conn.execute("DELETE FROM schema_migrations WHERE version=7")
    conn.commit()
    applied = dbmod.apply_migrations(conn)
    assert 7 in applied
    remaining = {r[0] for r in conn.execute("SELECT path FROM repo_files")}
    assert remaining == {"README.md", "AGENTS.md"}  # every .build row purged, docs kept

    pr = _project(report.build_slice(conn, projects=["tt2"]), "tt2")
    paths = [f["path"] for f in pr["repo_files"]]
    assert not any(".build" in p for p in paths)             # no agent-tooling files survive
    assert paths[0] == "README.md"                           # corpus starts with the README
    assert paths.index("README.md") < paths.index("AGENTS.md")
    assert pr["repo_files"][0]["content"] == "the real readme"


def test_repo_files_cross_remote_dedupe(tmp_path):
    """A project mapped to two remotes of one repo: a path stored under both repo_ids appears
    ONCE in the ranked corpus. Same blob_sha -> one copy; conflicting blob_sha -> the remote with
    the most primary-author commits wins (ticket 49)."""
    conn = dbmod.connect(tmp_path / "dedupe.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO projects(project_slug, display_name) VALUES ('tt2','TradeTrack2');
        INSERT INTO repos(repo_id, project_slug, is_excluded) VALUES
          ('adv','tt2',0),
          ('dr','tt2',0);
        INSERT INTO repo_files(repo_id, path, lang, content, is_doc, blob_sha) VALUES
          ('adv','README.md','Markdown','shared readme',1,'sha-same'),
          ('dr','README.md','Markdown','shared readme',1,'sha-same'),
          ('adv','src/app.py','Python','ADV VERSION',0,'sha-adv'),
          ('dr','src/app.py','Python','DR VERSION',0,'sha-dr');
        """
    )
    # dr has MORE primary-author commits (2) than adv (1) -> dr's conflicting content wins.
    _insert_commit(conn, "c1", "dr", "2026-02-01", authored_utc="2026-02-01T00:00:00+00:00")
    _insert_commit(conn, "c2", "dr", "2026-02-02", authored_utc="2026-02-02T00:00:00+00:00")
    _insert_commit(conn, "c3", "adv", "2026-02-03", authored_utc="2026-02-03T00:00:00+00:00")
    conn.commit()

    pr = _project(report.build_slice(conn, projects=["tt2"]), "tt2")
    readmes = [f for f in pr["repo_files"] if f["path"] == "README.md"]
    apps = [f for f in pr["repo_files"] if f["path"] == "src/app.py"]
    assert len(readmes) == 1                       # identical blob -> one copy
    assert len(apps) == 1                          # conflicting blob -> one copy
    assert apps[0]["content"] == "DR VERSION"      # most-primary-author-commits repo wins


_WINNER = "CONTENT X (shared, highest-count winner)"
_LOSER = "CONTENT Y (divergent, lower count)"


def _three_remote_winner(tmp_path, db_name, repo_order):
    """Seed ONE project (tt3) with ONE path 'src/app.py' present in three mapped repos:
      z -> blob X, 10 primary-author commits (the argmax);
      a -> blob X,  1 primary-author commit  (same content as z);
      m -> blob Y,  5 primary-author commits (DIVERGENT content).
    repo_files rows are inserted in `repo_order` so the ORDER BY-less SELECT in
    _project_repo_files feeds the reducer rows in that order (this is the axis the old two-branch
    reducer was sensitive to). Returns the single deduped 'src/app.py' content."""
    conn = dbmod.connect(tmp_path / db_name)
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO projects(project_slug, display_name) VALUES ('tt3','TradeTrack3');
        INSERT INTO repos(repo_id, project_slug, is_excluded) VALUES
          ('z','tt3',0),
          ('a','tt3',0),
          ('m','tt3',0);
        """
    )
    files = {
        "z": ("z", "src/app.py", "Python", _WINNER, 0, "sha-X"),
        "a": ("a", "src/app.py", "Python", _WINNER, 0, "sha-X"),   # same blob as z (sha-X)
        "m": ("m", "src/app.py", "Python", _LOSER, 0, "sha-Y"),    # divergent blob
    }
    for rid in repo_order:
        conn.execute(
            "INSERT INTO repo_files(repo_id, path, lang, content, is_doc, blob_sha) "
            "VALUES (?,?,?,?,?,?)",
            files[rid],
        )
    # Primary-author commit counts: z=10 (max) > m=5 > a=1. z (blob X) must win the argmax.
    n = 0
    for rid, k in (("z", 10), ("m", 5), ("a", 1)):
        for _ in range(k):
            n += 1
            _insert_commit(conn, f"{rid}{n}", rid, "2026-02-01",
                           authored_utc=f"2026-02-01T00:{n // 60:02d}:{n % 60:02d}+00:00")
    conn.commit()
    pr = _project(report.build_slice(conn, projects=["tt3"]), "tt3")
    apps = [f for f in pr["repo_files"] if f["path"] == "src/app.py"]
    assert len(apps) == 1                          # 3 remotes collapse to one row
    return apps[0]["content"]


def test_repo_files_cross_remote_three_way_argmax_order_independent(tmp_path):
    """3-remote straddle where the highest-count repo (z, 10 commits) shares a blob with a low-count
    repo (a, 1 commit) while a mid-count repo (m, 5 commits) holds divergent content - the z/a/m
    counterexample. The AC ("most primary-author commits wins") requires z's content. The old
    two-branch reducer flipped the winner with DB row order: [z,a,m] yielded m's blob, [m,z,a]
    yielded z's. The single argmax (most primary-author commits, tie-break lower repo_id) is
    order-independent, so BOTH insert orders must keep z's content (ticket 49 rework)."""
    zam = _three_remote_winner(tmp_path, "three_zam.db", ["z", "a", "m"])
    mza = _three_remote_winner(tmp_path, "three_mza.db", ["m", "z", "a"])
    assert zam == _WINNER          # highest-count repo's content wins, order [z,a,m]
    assert mza == _WINNER          # ... and order [m,z,a]
    assert zam == mza              # order-independent: same winner regardless of row order


# ------------------------------------------------- Phase 7 (ticket 53): windowed evolution section


def _evo_fixture(tmp_path):
    """pE (r_e active + r_e_ex excluded) with repo_file_versions + commit_files churn + windowed
    tickets(completed_utc) / PRs(merged_utc) / tags(is_release, created_utc). Jan = pre-window
    baseline, Feb = in window, Mar = out of window, so a Feb window exercises every boundary."""
    conn = dbmod.connect(tmp_path / "evo.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO projects(project_slug, display_name) VALUES ('pE','Evo Project');
        INSERT INTO repos(repo_id, project_slug, github_full_name, is_excluded) VALUES
          ('r_e','pE','dan/pe',0),
          ('r_e_ex','pE','dan/pe-fork',1);

        -- doc/manifest versions: README pre-window (Jan) + in-window (Feb) + out-of-window (Mar),
        -- a docs/ file and a manifest in window, and an excluded-repo file that must NEVER surface.
        INSERT INTO repo_file_versions(repo_id, path, blob_sha, sha, authored_utc) VALUES
          ('r_e','README.md','rm-jan','cjan','2026-01-05T00:00:00+00:00'),
          ('r_e','README.md','rm-feb','cfeb','2026-02-10T00:00:00+00:00'),
          ('r_e','docs/design.md','dd-feb','cfeb2','2026-02-12T00:00:00+00:00'),
          ('r_e','package.json','pk-feb','cfeb3','2026-02-14T00:00:00+00:00'),
          ('r_e','README.md','rm-mar','cmar','2026-03-20T00:00:00+00:00'),
          ('r_e_ex','LEAK.md','lk','cx','2026-02-11T00:00:00+00:00');

        INSERT INTO plane_tickets(id, project, identifier, title, state, project_slug,
                                  created_utc, updated_utc, completed_utc) VALUES
          ('T1','pE','PE-1','done in window','Done','pE',
           '2026-02-01T00:00:00+00:00','2026-02-02T00:00:00+00:00','2026-02-20T00:00:00+00:00'),
          ('T2','pE','PE-2','done out of window','Done','pE',
           '2026-01-01T00:00:00+00:00','2026-01-02T00:00:00+00:00','2026-03-25T00:00:00+00:00'),
          ('T3','pE','PE-3','still open','Todo','pE',
           '2026-02-01T00:00:00+00:00','2026-02-02T00:00:00+00:00',NULL);

        INSERT INTO github_prs(id, repo_id, number, title, state, merged_utc) VALUES
          ('pr1','r_e',10,'merged in window','merged','2026-02-15T00:00:00+00:00'),
          ('pr2','r_e',11,'merged out of window','merged','2026-03-30T00:00:00+00:00'),
          ('pr3','r_e',12,'open PR','open',NULL);

        INSERT INTO github_tags(repo_id, name, created_utc, is_release, release_name) VALUES
          ('r_e','v1.0','2026-02-18T00:00:00+00:00',1,'Release 1.0'),
          ('r_e','v0.9','2026-01-18T00:00:00+00:00',1,'Release 0.9 out of window'),
          ('r_e','internal','2026-02-19T00:00:00+00:00',0,NULL);
        """
    )
    # commits + commit_files so changed_files ranks by windowed churn (README highest = 45)
    _insert_commit(conn, "cfeb", "r_e", "2026-02-10", authored_utc="2026-02-10T00:00:00+00:00")
    _insert_commit(conn, "cfeb2", "r_e", "2026-02-12", authored_utc="2026-02-12T00:00:00+00:00")
    _insert_commit(conn, "cfeb3", "r_e", "2026-02-14", authored_utc="2026-02-14T00:00:00+00:00")
    conn.executemany(
        "INSERT INTO commit_files(sha, path, insertions, deletions, lang) VALUES (?,?,?,?,?)",
        [
            ("cfeb", "README.md", 40, 5, "Markdown"),       # highest churn -> ranked first
            ("cfeb2", "docs/design.md", 8, 1, "Markdown"),
            ("cfeb3", "package.json", 3, 0, "JSON"),
        ],
    )
    conn.commit()
    return conn


def test_evolution_section_windowed(tmp_path):
    conn = _evo_fixture(tmp_path)
    ev = _project(
        report.build_slice(conn, since="2026-02-01", until="2026-02-28", projects=["pE"]), "pE"
    )["evolution"]
    # changed_files: only the in-window doc/manifest versions; excluded repo's LEAK.md absent
    paths = [c["path"] for c in ev["changed_files"]]
    assert set(paths) == {"README.md", "docs/design.md", "package.json"}
    assert "LEAK.md" not in paths
    # ranked by windowed churn: README (45) first; its in-window version_count is 1 (Jan/Mar out)
    assert ev["changed_files"][0]["path"] == "README.md"
    readme = next(c for c in ev["changed_files"] if c["path"] == "README.md")
    assert readme["version_count"] == 1 and readme["churn"] == 45
    # churn-by-area present (dir + lang)
    assert {a["area"] for a in ev["churn_by_area_dir"]} >= {"(root)", "docs"}
    assert {a["area"] for a in ev["churn_by_area_lang"]} >= {"Markdown", "JSON"}
    # windowed activity: ONLY the in-window completed ticket / merged PR / release
    assert [t["identifier"] for t in ev["tickets_completed"]] == ["PE-1"]
    assert [p["number"] for p in ev["prs_merged"]] == [10]
    assert [t["release_name"] for t in ev["tags_released"]] == ["Release 1.0"]
    # snapshot-only (no mirrors_root): diffs skipped, section still present, build_slice did not raise
    assert ev["diffs"] and all(d["kind"] == "skipped" for d in ev["diffs"])
    assert ev["local_only"] is False


def test_evolution_degrades_snapshot_only_and_stores_no_diff_text(tmp_path):
    conn = _evo_fixture(tmp_path)
    ev = _project(
        report.build_slice(conn, since="2026-02-01", until="2026-02-28", projects=["pE"]), "pE"
    )["evolution"]
    # mirrors_root=None -> diffs skipped, section snapshot-only, no raise
    assert ev["changed_files"]  # snapshot data still present
    assert all(d["kind"] == "skipped" and "snapshot-only" in (d["reason"] or "") for d in ev["diffs"])
    # the index stores ONLY the index columns - no diff/patch text column exists
    cols = {r[1] for r in conn.execute("PRAGMA table_info(repo_file_versions)")}
    assert cols == {"repo_id", "path", "blob_sha", "sha", "authored_utc"}
    # and no stored value carries a unified-diff marker (index is blob shas, not diff text)
    for (blob,) in conn.execute("SELECT blob_sha FROM repo_file_versions"):
        assert "@@" not in (blob or "") and "diff --git" not in (blob or "")


def test_evolution_local_only_repo_flagged_and_no_diff(tmp_path):
    conn = dbmod.connect(tmp_path / "local.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        "INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);"
        "INSERT INTO projects(project_slug, display_name) VALUES ('pL','Local Only');"
        "INSERT INTO repos(repo_id, project_slug, github_full_name, is_excluded) "
        "VALUES ('local:abc','pL',NULL,0);"
        "INSERT INTO repo_file_versions(repo_id, path, blob_sha, sha, authored_utc) "
        "VALUES ('local:abc','README.md','b1','c1','2026-02-10T00:00:00+00:00');"
    )
    conn.commit()
    # mirrors_root supplied, but the repo is local-only (github_full_name NULL) -> snapshot-only,
    # diffs skipped with a local-only reason, local_only flagged; build_slice does NOT raise.
    ev = _project(
        report.build_slice(conn, since="2026-02-01", until="2026-02-28",
                           projects=["pL"], mirrors_root="/nonexistent"), "pL"
    )["evolution"]
    assert ev["local_only"] is True
    assert [c["path"] for c in ev["changed_files"]] == ["README.md"]
    assert all(d["kind"] == "skipped" and "local-only" in (d["reason"] or "") for d in ev["diffs"])


def test_evolution_on_demand_diff_from_mirror(tmp_path, repo_builder):
    """With a real bare mirror + mirrors_root supplied, a changed doc yields a non-empty, bounded
    diff summary GENERATED AT CALL TIME from the mirror (git diff of two indexed blob shas)."""
    from worklog import harvest_git_mirror as gm

    conn = dbmod.connect(tmp_path / "diff.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        "INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);"
        "INSERT INTO projects(project_slug, display_name) VALUES ('pE','Evo');"
    )
    conn.commit()
    # README rewritten across the window: v1 (Jan, baseline) -> v2 (Feb, in window)
    repo_builder.commit("README.md", "# original\nline a\n", "dan@freepdx.com", "Dan",
                        "2026-01-10T12:00:00-08:00", "v1")
    repo_builder.commit("README.md", "# rewritten\nline b\n", "dan@freepdx.com", "Dan",
                        "2026-02-15T12:00:00-08:00", "v2")
    mirrors_root = tmp_path / "mirrors"
    (mirrors_root / "danrichardson").mkdir(parents=True)
    mirror = repo_builder.mirror(mirrors_root / "danrichardson" / "foo.git")
    remote = "https://github.com/danrichardson/foo.git"
    with conn:
        gm.harvest_file_versions(conn, mirror, remote, github_full_name="danrichardson/foo")
    conn.execute("UPDATE repos SET project_slug='pE' WHERE github_full_name='danrichardson/foo'")
    conn.commit()

    ev = _project(
        report.build_slice(conn, since="2026-02-01", until="2026-02-28",
                           projects=["pE"], mirrors_root=str(mirrors_root)), "pE"
    )["evolution"]
    diffs = {d["path"]: d for d in ev["diffs"]}
    assert "README.md" in diffs
    d = diffs["README.md"]
    assert d["kind"] == "diff"                            # baseline (Jan) -> latest (Feb)
    assert d["summary"]                                   # non-empty, generated at call time
    assert len(d["summary"]) <= report._EVOLUTION_DIFF_CHARS
    assert "rewritten" in d["summary"]                   # the new content shows in the +lines
    assert ev["local_only"] is False
    # still nothing persisted: repo_file_versions is index-only
    cols = {r[1] for r in conn.execute("PRAGMA table_info(repo_file_versions)")}
    assert cols == {"repo_id", "path", "blob_sha", "sha", "authored_utc"}


# ------------------------------------------------------------------------- helper


def _project(slice_, slug):
    return next(p for p in slice_["projects"] if p["project_slug"] == slug)
