"""1.2 - git_mirror harvester: parse, upsert-by-SHA, incremental, exclusion, window."""

from worklog import config as configmod
from worklog import db as dbmod
from worklog import harvest_git_mirror as gm
from worklog import seed as seedmod

DAN = ("dan@freepdx.com", "Dan Richardson")
COLLAB = ("collaborator@example.com", "Alex Collaborator")


def _db(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, configmod.load())
    return conn


def _build_repo(repo_builder):
    # in-window Dan commits, one collaborator commit, a pre-window commit, and a merge.
    repo_builder.commit("a.txt", "one\ntwo\nthree\n", *DAN, "2026-02-10T12:00:00-08:00", "feat one")
    repo_builder.commit("a.txt", "one\ntwo\nTHREE\nfour\n", *DAN, "2026-03-15T12:00:00-08:00", "feat two")
    repo_builder.commit("b.txt", "collab\n", *COLLAB, "2026-04-01T12:00:00-08:00", "collab change")
    repo_builder.commit("old.txt", "old\n", *DAN, "2025-12-01T12:00:00-08:00", "pre-window")
    feat_sha, merge_sha = repo_builder.merge_branch("c.txt", *DAN, "2026-04-20T12:00:00-08:00")
    return feat_sha, merge_sha


def test_harvest_upserts_fields_and_dedups(tmp_path, repo_builder):
    conn = _db(tmp_path)
    feat_sha, merge_sha = _build_repo(repo_builder)
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/foo.git"

    with conn:
        added = gm.harvest_mirror(conn, mirror, remote, since="2026-01-01")
    assert added > 0

    # repo_id set from remote; not excluded
    repo = conn.execute("SELECT repo_id, is_excluded FROM repos").fetchone()
    assert repo["repo_id"] == "github.com/danrichardson/foo"
    assert repo["is_excluded"] == 0

    # pre-window commit filtered out
    subjects = {r[0] for r in conn.execute("SELECT subject FROM commits")}
    assert "pre-window" not in subjects
    assert "feat one" in subjects

    # field correctness on the first Dan commit (3 insertions, 1 file, not a merge)
    c1 = conn.execute(
        "SELECT insertions, deletions, files_changed, is_merge, authored_date_local, "
        "author_email FROM commits WHERE subject='feat one'").fetchone()
    assert (c1["insertions"], c1["files_changed"], c1["is_merge"]) == (3, 1, 0)
    assert c1["authored_date_local"] == "2026-02-10"
    assert c1["author_email"] == "dan@freepdx.com"

    # merge captured with is_merge=1
    assert conn.execute(
        "SELECT is_merge FROM commits WHERE sha=?", (merge_sha,)).fetchone()[0] == 1

    # re-run adds nothing (INSERT OR IGNORE on sha)
    with conn:
        again = gm.harvest_mirror(conn, mirror, remote, since="2026-01-01")
    assert again == 0


def test_dan_views_exclude_collaborator_and_merge(tmp_path, repo_builder):
    conn = _db(tmp_path)
    feat_sha, merge_sha = _build_repo(repo_builder)
    mirror = repo_builder.mirror(tmp_path / "m.git")
    with conn:
        gm.harvest_mirror(conn, mirror, "https://github.com/danrichardson/foo.git", since="2026-01-01")
    dan = {r[0] for r in conn.execute(
        "SELECT c.subject FROM v_dan_commits d JOIN commits c ON c.sha = d.sha")}
    # Dan non-merge in-window: feat one, feat two, feature commit. Not collab, not the merge.
    assert dan == {"feat one", "feat two", "feature commit"}


def test_excluded_repo_contributes_zero_dan_commits(tmp_path, repo_builder):
    conn = _db(tmp_path)
    _build_repo(repo_builder)
    mirror = repo_builder.mirror(tmp_path / "m.git")
    # 'signoz' is on the exclusion list -> repo flagged, 0 Dan commits despite Dan authoring
    with conn:
        gm.harvest_mirror(conn, mirror, "https://github.com/danrichardson/signoz.git", since="2026-01-01")
    assert conn.execute("SELECT is_excluded FROM repos").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM v_dan_commits").fetchone()[0] == 0


def test_incremental_highwater_picks_up_new_commits(tmp_path, repo_builder):
    conn = _db(tmp_path)
    _build_repo(repo_builder)
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/foo.git"
    with conn:
        gm.harvest_mirror(conn, mirror, remote, since="2026-01-01")
    n_before = conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0]

    # add a NEW commit, re-fetch the mirror, run incrementally
    repo_builder.commit("a.txt", "grow\n", *DAN, "2026-05-01T12:00:00-08:00", "feat three")
    gm.ensure_mirror(str(repo_builder.src), mirror)  # fetch --all --prune
    with conn:
        added = gm.harvest_mirror(conn, mirror, remote, since="2026-01-01", full=False)
    assert added == 1
    assert conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0] == n_before + 1
    assert "feat three" in {r[0] for r in conn.execute("SELECT subject FROM commits")}


def test_parse_log_handles_binary_and_multifile():
    out = (
        f"{gm.RS}sha1{gm.FS}2026-02-01T00:00:00-08:00{gm.FS}2026-02-01T00:00:00-08:00"
        f"{gm.FS}dan@freepdx.com{gm.FS}Dan{gm.FS}p0{gm.FS}subject one\n"
        "3\t1\tfile.py\n-\t-\timage.png\n"
        f"{gm.RS}sha2{gm.FS}2026-02-02T00:00:00-08:00{gm.FS}2026-02-02T00:00:00-08:00"
        f"{gm.FS}dan@freepdx.com{gm.FS}Dan{gm.FS}p1 p2{gm.FS}a merge\n"
    )
    recs = gm.parse_log(out)
    assert len(recs) == 2
    assert recs[0]["insertions"] == 3 and recs[0]["deletions"] == 1
    assert recs[0]["files_changed"] == 2  # binary file counts, contributes 0 lines
    assert recs[0]["is_merge"] == 0
    assert recs[1]["is_merge"] == 1  # two parents


def test_discover_repos_paginates_with_fake_fetcher():
    pages = {
        "https://api.github.com/users/danrichardson/repos?per_page=100&page=1&type=all&sort=full_name":
            [{"name": f"r{i}", "full_name": f"danrichardson/r{i}",
              "clone_url": f"https://github.com/danrichardson/r{i}.git",
              "fork": False, "language": "Python"} for i in range(100)],
        "https://api.github.com/users/danrichardson/repos?per_page=100&page=2&type=all&sort=full_name":
            [{"name": "last", "full_name": "danrichardson/last",
              "clone_url": "https://github.com/danrichardson/last.git",
              "fork": True, "language": None}],
    }
    got = gm.discover_repos(["danrichardson"], token="x", kind="users",
                            fetch_json=lambda url, token: pages.get(url, []))
    assert len(got) == 101
    assert got[-1]["name"] == "last" and got[-1]["is_fork"] == 1
