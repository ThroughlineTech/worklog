"""1.2 - git_mirror harvester: parse, upsert-by-SHA, incremental, exclusion, window."""

import urllib.error
from urllib.parse import parse_qs, urlparse

import pytest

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
    repo_builder.commit("b.txt", "collab\n", *COLLAB, "2026-04-01T12:00:00-08:00", "collaborator change")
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
    # Dan non-merge in-window: feat one, feat two, feature commit. Not the collaborator, not the merge.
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
    # no-body records still yield an empty body (not an error / not None)
    assert recs[0]["body"] == "" and recs[1]["body"] == ""


def test_parse_log_captures_multiline_body_and_churn():
    # A hand-built record shaped exactly as real git emits it: multi-line body (with an
    # internal BLANK line) first, then git's blank separator, then the numstat block last.
    body = "why this matters\nsecond detail line\n\nfinal paragraph after a blank"
    out = (
        f"{gm.RS}sha9{gm.FS}2026-02-01T00:00:00-08:00{gm.FS}2026-02-01T00:00:00-08:00"
        f"{gm.FS}dan@freepdx.com{gm.FS}Dan{gm.FS}p0{gm.FS}subject nine{gm.FS}why this matters\n"
        "second detail line\n\nfinal paragraph after a blank\n"
        "\n"                       # git's blank separator between body and numstat
        "5\t2\tfile.py\n-\t-\timg.png\n"
    )
    recs = gm.parse_log(out)
    assert len(recs) == 1
    assert recs[0]["subject"] == "subject nine"       # subject untouched by body split
    assert recs[0]["body"] == body                    # full multi-line body incl. blank line
    assert recs[0]["insertions"] == 5 and recs[0]["deletions"] == 2  # churn parsed
    assert recs[0]["files_changed"] == 2


def test_harvest_captures_multiline_body_with_numstat(tmp_path, repo_builder):
    conn = _db(tmp_path)
    body = "why this change matters\nand a second detail line\n\nfinal paragraph after blank"
    sha = repo_builder.commit("a.txt", "one\ntwo\nthree\n", *DAN,
                              "2026-02-10T12:00:00-08:00", "feat with body", body=body)
    mirror = repo_builder.mirror(tmp_path / "m.git")
    with conn:
        gm.harvest_mirror(conn, mirror, "https://github.com/danrichardson/foo.git",
                          since="2026-01-01")
    row = conn.execute(
        "SELECT subject, body, insertions, files_changed, is_merge FROM commits WHERE sha=?",
        (sha,)).fetchone()
    assert row["body"] == body                       # (a) full multi-line body captured
    assert row["subject"] == "feat with body"        # (b) subject still correct
    assert row["is_merge"] == 0
    assert (row["insertions"], row["files_changed"]) == (3, 1)  # (c) churn still parses


def test_full_backfills_body_for_already_stored_commits(tmp_path, repo_builder):
    conn = _db(tmp_path)
    body = "detailed rationale for the change\n\nsecond paragraph of the body"
    sha = repo_builder.commit("a.txt", "one\n", *DAN, "2026-02-10T12:00:00-08:00",
                              "feat with body", body=body)
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/foo.git"
    with conn:
        added = gm.harvest_mirror(conn, mirror, remote, since="2026-01-01")
    assert added == 1

    # simulate a pre-existing body-less row (e.g. a commit stored before this migration/ticket)
    with conn:
        conn.execute("UPDATE commits SET body=NULL WHERE sha=?", (sha,))
    subj_before = conn.execute(
        "SELECT subject FROM commits WHERE sha=?", (sha,)).fetchone()[0]

    # an incremental (non-full) re-run adds nothing AND does not backfill the body
    with conn:
        again = gm.harvest_mirror(conn, mirror, remote, since="2026-01-01", full=False)
    assert again == 0
    assert conn.execute("SELECT body FROM commits WHERE sha=?", (sha,)).fetchone()[0] is None

    # --full backfills the body of the already-stored row WITHOUT re-inserting (added stays 0),
    # without changing the subject, and without duplicating the row (SHA dedup holds)
    with conn:
        again_full = gm.harvest_mirror(conn, mirror, remote, since="2026-01-01", full=True)
    assert again_full == 0
    row = conn.execute(
        "SELECT subject, body FROM commits WHERE sha=?", (sha,)).fetchone()
    assert row["body"] == body
    assert row["subject"] == subj_before
    assert conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0] == 1


# ------------------------------------------------------------ per-file churn (ticket 51)

def test_parse_log_captures_per_file_stats():
    # A multi-file commit (text + binary) then a merge (the merges pass carries no --numstat).
    out = (
        f"{gm.RS}sha1{gm.FS}2026-02-01T00:00:00-08:00{gm.FS}2026-02-01T00:00:00-08:00"
        f"{gm.FS}dan@freepdx.com{gm.FS}Dan{gm.FS}p0{gm.FS}subject one\n"
        "3\t1\tsrc/app.py\n-\t-\timage.png\n"
        f"{gm.RS}sha2{gm.FS}2026-02-02T00:00:00-08:00{gm.FS}2026-02-02T00:00:00-08:00"
        f"{gm.FS}dan@freepdx.com{gm.FS}Dan{gm.FS}p1 p2{gm.FS}a merge\n"
    )
    recs = gm.parse_log(out)
    # per-file path + lines captured; a binary file (- / -) is 0/0 but STILL a row
    assert recs[0]["file_stats"] == [
        {"path": "src/app.py", "insertions": 3, "deletions": 1},
        {"path": "image.png", "insertions": 0, "deletions": 0},
    ]
    # the aggregates are UNCHANGED by the new capture (3 ins, 1 del, 2 files)
    assert (recs[0]["insertions"], recs[0]["deletions"], recs[0]["files_changed"]) == (3, 1, 2)
    # a merge (no numstat block) yields an empty file_stats
    assert recs[1]["file_stats"] == []


def test_harvest_populates_commit_files_idempotent_and_full_backfill(tmp_path, repo_builder):
    conn = _db(tmp_path)
    sha1 = repo_builder.commit("src/app.py", "one\ntwo\nthree\n", *DAN,
                               "2026-02-10T12:00:00-08:00", "feat one")
    sha2 = repo_builder.commit("docs/readme.md", "# hi\nline\n", *DAN,
                               "2026-03-15T12:00:00-08:00", "feat two")
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/foo.git"
    with conn:
        gm.harvest_mirror(conn, mirror, remote, since="2026-01-01")

    # commit_files rows exist with correct path/ins/del and lang from _LANG_BY_EXT
    rows = {(r[0], r[1]): (r[2], r[3], r[4]) for r in conn.execute(
        "SELECT sha, path, insertions, deletions, lang FROM commit_files")}
    assert rows[(sha1, "src/app.py")] == (3, 0, "Python")      # .py -> Python
    assert rows[(sha2, "docs/readme.md")] == (2, 0, "Markdown")  # .md -> Markdown
    n_before = conn.execute("SELECT COUNT(*) FROM commit_files").fetchone()[0]
    assert n_before == 2

    # a second incremental harvest does NOT duplicate rows (idempotent via the unique index)
    with conn:
        gm.harvest_mirror(conn, mirror, remote, since="2026-01-01", full=False)
    assert conn.execute("SELECT COUNT(*) FROM commit_files").fetchone()[0] == n_before

    # simulate a commit stored BEFORE the feature: drop sha2's per-file rows. sha2 is inside the
    # incremental --since window (highwater - slack), so it IS re-seen on the next run.
    with conn:
        conn.execute("DELETE FROM commit_files WHERE sha=?", (sha2,))

    # an incremental (non-full) re-run re-sees sha2 (rowcount==0) but does NOT backfill it
    with conn:
        gm.harvest_mirror(conn, mirror, remote, since="2026-01-01", full=False)
    assert conn.execute(
        "SELECT COUNT(*) FROM commit_files WHERE sha=?", (sha2,)).fetchone()[0] == 0

    # --full backfills the missing per-file rows for the already-stored commit
    with conn:
        gm.harvest_mirror(conn, mirror, remote, since="2026-01-01", full=True)
    back = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT path, insertions, deletions, lang FROM commit_files WHERE sha=?", (sha2,))}
    assert back["docs/readme.md"] == (2, 0, "Markdown")


def _repo(full_name, **extra):
    owner = full_name.split("/", 1)[0]
    return {
        "name": full_name.split("/", 1)[1], "full_name": full_name,
        "clone_url": f"https://github.com/{full_name}.git",
        "fork": False, "language": "Python", "owner": {"login": owner},
        **extra,
    }


def test_discover_repos_paginates_and_dedupes():
    # 101 repos across 2 pages of /users/danrichardson/repos; discover_repos also probes
    # /user/repos and /orgs/danrichardson/repos, which return nothing here.
    page1 = [_repo(f"danrichardson/r{i}") for i in range(100)]
    page2 = [_repo("danrichardson/last", fork=True, language=None)]

    def fetch_json(url, token):
        parsed = urlparse(url)
        page = int(parse_qs(parsed.query).get("page", ["1"])[0])
        if parsed.path == "/users/danrichardson/repos":
            return page1 if page == 1 else (page2 if page == 2 else [])
        return []

    got = gm.discover_repos(["danrichardson"], token="x", fetch_json=fetch_json)
    assert len(got) == 101
    assert got[-1]["name"] == "last" and got[-1]["is_fork"] == 1


def test_discover_repos_owner_reaches_private_repos_via_user_repos():
    # The token owner's private repos only ever appear on /user/repos, never on
    # /users/{owner}/repos (which is public-only) - this is the AC 1 owner-routing case.
    def fetch_json(url, token):
        if urlparse(url).path == "/user/repos":
            return [_repo("danrichardson/secret-project", private=True)]
        return []

    got = gm.discover_repos(["danrichardson"], token="x", fetch_json=fetch_json)
    assert [r["full_name"] for r in got] == ["danrichardson/secret-project"]


def test_discover_repos_org_routes_to_orgs_endpoint():
    def fetch_json(url, token):
        parsed = urlparse(url)
        if parsed.path == "/orgs/ThroughlineTech/repos":
            return [_repo("ThroughlineTech/site")]
        if parsed.path == "/users/ThroughlineTech/repos":
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return []

    got = gm.discover_repos(["ThroughlineTech"], token="x", fetch_json=fetch_json)
    assert [r["full_name"] for r in got] == ["ThroughlineTech/site"]


def test_discover_repos_user_not_org_falls_back_past_404():
    # collaborator-gh is a user, not an org: /orgs/collaborator-gh/repos 404s and must not abort
    # discovery - /users/collaborator-gh/repos is still tried and its repos still returned.
    def fetch_json(url, token):
        parsed = urlparse(url)
        if parsed.path == "/orgs/collaborator-gh/repos":
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        if parsed.path == "/users/collaborator-gh/repos":
            return [_repo("collaborator-gh/giraffe-tools")]
        return []

    got = gm.discover_repos(["collaborator-gh"], token="x", fetch_json=fetch_json)
    assert [r["full_name"] for r in got] == ["collaborator-gh/giraffe-tools"]


def test_discover_repos_dedupes_same_repo_seen_on_two_endpoints():
    dual = _repo("danrichardson/dual")

    def fetch_json(url, token):
        if urlparse(url).path in ("/user/repos", "/users/danrichardson/repos"):
            return [dual]
        return []

    got = gm.discover_repos(["danrichardson"], token="x", fetch_json=fetch_json)
    assert len(got) == 1


def test_ensure_mirror_clones_and_refetches_with_token(tmp_path, repo_builder):
    repo_builder.commit("a.txt", "one\n", *DAN, "2026-02-10T12:00:00-08:00", "feat one")
    mirror = tmp_path / "priv.git"

    gm.ensure_mirror(str(repo_builder.src), mirror, token="tok3n-abc")  # first sight: clone
    assert (mirror / "HEAD").exists()
    config_text = (mirror / "config").read_text(encoding="utf-8")
    assert "tok3n-abc" not in config_text  # never persisted to the mirror's git config

    repo_builder.commit("a.txt", "two\n", *DAN, "2026-02-11T12:00:00-08:00", "feat two")
    gm.ensure_mirror(str(repo_builder.src), mirror, token="tok3n-abc")  # subsequent: fetch


def test_auth_args_uses_basic_x_access_token():
    # GitHub git-HTTPS rejects a `bearer` header; the PAT must go as HTTP Basic x-access-token.
    import base64

    args = gm._auth_args("super-secret-tok")
    assert args[0] == "-c"
    assert args[1].startswith("http.extraheader=AUTHORIZATION: basic ")
    b64 = args[1].split("basic ", 1)[1]
    assert base64.b64decode(b64).decode() == "x-access-token:super-secret-tok"
    assert "bearer" not in args[1].lower()
    assert gm._auth_args(None) == []


def test_ensure_mirror_redacts_token_on_failure(tmp_path):
    mirror = tmp_path / "bad.git"
    bogus_url = str(tmp_path / "does-not-exist")

    with pytest.raises(RuntimeError) as exc:
        gm.ensure_mirror(bogus_url, mirror, token="super-secret-tok")
    msg = str(exc.value)
    # neither the raw token nor its base64 credential form may leak
    import base64

    b64 = base64.b64encode(b"x-access-token:super-secret-tok").decode()
    assert "super-secret-tok" not in msg
    assert b64 not in msg
    assert "***" in msg


# --------------------------------------------------------------- main() auto-discovery wiring
#
# Phase 3 audit follow-up: main() previously only accepted explicit --mirror path=url specs,
# so `worklog harvest --sources git_mirror` (no --mirror flags, as the CLI always invokes it -
# see worklog/cli.py's _build_harvest_argv) was a silent no-op. These tests exercise the fixed
# discover_repos -> ensure_mirror -> harvest_mirror wiring end-to-end without any real network
# call: discover_repos is monkeypatched to return one repo whose "clone_url" is a real local
# git repo (tests/conftest.py's RepoBuilder), which `git clone --mirror` can clone same as a
# remote URL.

def test_main_auto_discovers_clones_and_harvests_when_no_mirror_given(tmp_path, repo_builder, monkeypatch):
    repo_builder.commit("a.txt", "one\n", *DAN, "2026-02-10T12:00:00-08:00", "feat one")

    def fake_discover_repos(accounts, token, fetch_json=None):
        assert accounts == ["danrichardson", "ThroughlineTech", "collaborator-gh"]  # from worklog.toml
        assert token == "tok3n-abc"
        return [{
            "name": "foo", "full_name": "danrichardson/foo",
            "clone_url": str(repo_builder.src), "is_fork": 0, "language": "Python",
        }]

    monkeypatch.setattr(gm, "discover_repos", fake_discover_repos)

    env_file = tmp_path / ".env"
    env_file.write_text("GITHUB_TOKEN=tok3n-abc\n", encoding="utf-8")
    db_path = tmp_path / "w.db"
    mirrors_root = tmp_path / "mirrors"

    rc = gm.main([str(db_path), "--mirrors-root", str(mirrors_root),
                 "--env-file", str(env_file), "--since", "2026-01-01"])
    assert rc == 0

    # actually cloned (not just harvested from an already-prepared path)
    assert (mirrors_root / "danrichardson" / "foo.git" / "HEAD").exists()

    conn = dbmod.connect(db_path)
    assert conn.execute("SELECT subject FROM commits").fetchone()[0] == "feat one"
    assert tuple(conn.execute(
        "SELECT github_full_name, is_fork FROM repos").fetchone()) == ("danrichardson/foo", 0)

    # re-running is idempotent: fetches instead of re-cloning, adds no duplicate commits
    rc2 = gm.main([str(db_path), "--mirrors-root", str(mirrors_root),
                  "--env-file", str(env_file), "--since", "2026-01-01"])
    assert rc2 == 0
    assert conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0] == 1


def test_main_auto_discovery_requires_github_token(tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "discover_repos", lambda *a, **k: pytest.fail("should not be called"))
    env_file = tmp_path / ".env"
    env_file.write_text("# no token here\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        gm.main([str(tmp_path / "w.db"), "--env-file", str(env_file)])


def test_main_explicit_mirror_flag_bypasses_auto_discovery(tmp_path, repo_builder, monkeypatch):
    """--mirror still works exactly as before and never calls discover_repos."""
    repo_builder.commit("a.txt", "one\n", *DAN, "2026-02-10T12:00:00-08:00", "feat one")
    mirror = repo_builder.mirror(tmp_path / "m.git")
    monkeypatch.setattr(gm, "discover_repos", lambda *a, **k: pytest.fail("should not be called"))

    db_path = tmp_path / "w.db"
    rc = gm.main([str(db_path), "--mirror", f"{mirror}=https://github.com/danrichardson/foo.git",
                 "--since", "2026-01-01"])
    assert rc == 0
    conn = dbmod.connect(db_path)
    assert conn.execute("SELECT subject FROM commits").fetchone()[0] == "feat one"


def test_main_skips_a_failing_repo_and_harvests_the_rest(tmp_path, repo_builder, monkeypatch):
    """Per-repo resilience: one repo whose clone fails is logged + skipped, not fatal - the
    good repo still harvests and main() RETURNS (so cli.cmd_harvest records the harvest_runs row).
    """
    repo_builder.commit("a.txt", "one\n", *DAN, "2026-02-10T12:00:00-08:00", "feat one")

    def fake_discover_repos(accounts, token, fetch_json=None):
        return [
            {"name": "bad", "full_name": "danrichardson/bad",
             "clone_url": str(tmp_path / "does-not-exist"), "is_fork": 0},  # clone will fail
            {"name": "foo", "full_name": "danrichardson/foo",
             "clone_url": str(repo_builder.src), "is_fork": 0},             # clones fine
        ]

    monkeypatch.setattr(gm, "discover_repos", fake_discover_repos)
    env_file = tmp_path / ".env"
    env_file.write_text("GITHUB_TOKEN=tok3n-abc\n", encoding="utf-8")
    db_path = tmp_path / "w.db"
    mirrors_root = tmp_path / "mirrors"

    rc = gm.main([str(db_path), "--mirrors-root", str(mirrors_root),
                 "--env-file", str(env_file), "--since", "2026-01-01"])
    assert rc == 0  # partial success (not every repo failed) -> not a systemic failure

    conn = dbmod.connect(db_path)
    # the good repo was harvested despite the bad one failing first
    assert conn.execute("SELECT subject FROM commits").fetchone()[0] == "feat one"
    assert not (mirrors_root / "danrichardson" / "bad.git" / "HEAD").exists()
    assert (mirrors_root / "danrichardson" / "foo.git" / "HEAD").exists()


def test_main_returns_nonzero_when_every_repo_fails(tmp_path, monkeypatch):
    """A systemic failure (every discovered repo fails to clone) still surfaces as exit 1."""
    def fake_discover_repos(accounts, token, fetch_json=None):
        return [
            {"name": "a", "full_name": "danrichardson/a", "clone_url": str(tmp_path / "nope-a")},
            {"name": "b", "full_name": "danrichardson/b", "clone_url": str(tmp_path / "nope-b")},
        ]

    monkeypatch.setattr(gm, "discover_repos", fake_discover_repos)
    env_file = tmp_path / ".env"
    env_file.write_text("GITHUB_TOKEN=tok3n-abc\n", encoding="utf-8")

    rc = gm.main([str(tmp_path / "w.db"), "--mirrors-root", str(tmp_path / "mirrors"),
                 "--env-file", str(env_file), "--since", "2026-01-01"])
    assert rc == 1


# --------------------------------------------------------------- 6.3 repo_files snapshot
#
# Snapshot each bare mirror's text corpus (docs + manifests + source) into repo_files with NO
# working tree checked out, so the report agent reads it as DB rows. classify_file is a pure
# unit-testable include/exclude/size-cap/is_doc/lang decision; snapshot_repo_files walks the
# mirror HEAD tree via git plumbing, is incremental by (repo_id, path, blob_sha), and skips
# excluded repos entirely.

def test_classify_file_include_exclude_size_cap():
    # a Markdown doc: included, flagged is_doc, lang Markdown
    assert gm.classify_file("README.md", 100) == (True, True, "Markdown")
    # python source: included, NOT a doc, lang Python
    assert gm.classify_file("src/app.py", 100) == (True, False, "Python")
    # node_modules subtree: excluded
    assert gm.classify_file("node_modules/left-pad/index.js", 100)[0] is False
    # lockfile: excluded (despite .json extension)
    assert gm.classify_file("package-lock.json", 100)[0] is False
    # image: excluded by extension
    assert gm.classify_file("assets/logo.png", 100)[0] is False
    # an ADR under docs/: included AND is_doc even though it is a nested markdown
    inc, is_doc, lang = gm.classify_file("docs/adr/0001-choose-sqlite.md", 100)
    assert (inc, is_doc, lang) == (True, True, "Markdown")
    # a manifest (has a known ext) is included but not a doc
    assert gm.classify_file("pyproject.toml", 100) == (True, False, "TOML")
    # a Dockerfile (no extension) is still stored as a manifest
    assert gm.classify_file("Dockerfile", 100) == (True, False, None)
    # over the size cap: excluded even though .py would otherwise be included
    assert gm.classify_file("src/generated.py", gm.SIZE_CAP + 1)[0] is False


def test_classify_file_excludes_agent_tooling_dirs():
    # Agent-tooling dirs (ticket 49) are junk for the narrative corpus: committed session logs,
    # transcripts, and machine config that otherwise starve the report budget (the tradetrack2
    # .build/sessions case). Excluded whether the dir is a LEADING or a NESTED path segment, and
    # since ticket 43 made classify_file the single choke point, this covers BOTH transports.
    excluded = [
        ".build/config.toml",
        ".build/sessions/2026-07-12-run.txt",   # the tradetrack2 starvation case
        "sub/.build/sessions/log.txt",          # nested
        ".claude/settings.json",
        "pkg/.claude/commands/foo.md",          # nested
        ".vscode/settings.json",
        "app/.vscode/launch.json",              # nested
        ".idea/workspace.xml",
        "svc/.idea/modules.xml",                # nested
        ".understand-anything/notes.md",
        "x/.understand-anything/y.md",          # nested
    ]
    for p in excluded:
        assert gm.classify_file(p, 100) == (False, False, None), p
    # .github is the deliberate exception - CI manifests carry project-shape value, still INCLUDED
    inc, is_doc, lang = gm.classify_file(".github/workflows/ci.yml", 100)
    assert inc is True and lang == "YAML"


def _snap_repo(repo_builder):
    """A repo with a doc, a source file, and three files that must all be excluded."""
    repo_builder.commit("README.md", "# Title\n\nsome prose\n", *DAN,
                        "2026-02-10T12:00:00-08:00", "docs")
    repo_builder.commit("src/app.py", "print('hi')\n", *DAN,
                        "2026-02-11T12:00:00-08:00", "code")
    repo_builder.commit("node_modules/dep.js", "module.exports = {}\n", *DAN,
                        "2026-02-12T12:00:00-08:00", "dep")            # junk dir
    repo_builder.commit("package-lock.json", '{"lockfileVersion": 3}\n', *DAN,
                        "2026-02-13T12:00:00-08:00", "lock")           # lockfile
    repo_builder.commit("big.py", "# " + ("a" * (gm.SIZE_CAP + 10)) + "\n", *DAN,
                        "2026-02-14T12:00:00-08:00", "oversize")       # over the cap


def test_snapshot_stores_docs_and_source_excludes_junk(tmp_path, repo_builder):
    conn = _db(tmp_path)
    _snap_repo(repo_builder)
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/foo.git"

    with conn:
        cov = gm.snapshot_repo_files(conn, mirror, remote)

    rows = {r["path"]: r for r in conn.execute(
        "SELECT path, blob_sha, size, lang, content, is_doc FROM repo_files")}
    # EXACTLY the doc + the source file are stored; junk/lockfile/oversize are absent
    assert set(rows) == {"README.md", "src/app.py"}
    assert rows["README.md"]["is_doc"] == 1
    assert rows["README.md"]["lang"] == "Markdown"
    # content stored faithfully from the blob (normalize newlines: Windows write_text -> CRLF)
    assert rows["README.md"]["content"].replace("\r\n", "\n") == "# Title\n\nsome prose\n"
    assert rows["src/app.py"]["is_doc"] == 0
    assert rows["src/app.py"]["lang"] == "Python"
    assert rows["src/app.py"]["content"].replace("\r\n", "\n") == "print('hi')\n"
    # coverage record
    assert cov["covered"] is True and cov["excluded"] is False
    assert cov["files_stored"] == 2
    assert cov["oversize"] >= 1  # big.py counted as oversize (a subset of files_excluded)


def test_snapshot_incremental_skips_unchanged_updates_changed(tmp_path, repo_builder):
    conn = _db(tmp_path)
    repo_builder.commit("README.md", "# One\n", *DAN, "2026-02-10T12:00:00-08:00", "a")
    repo_builder.commit("src/app.py", "print(1)\n", *DAN, "2026-02-11T12:00:00-08:00", "b")
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/foo.git"

    with conn:
        first = gm.snapshot_repo_files(conn, mirror, remote, run_utc="2026-06-01T00:00:00+00:00")
    assert first["files_stored"] == 2 and first["files_unchanged"] == 0
    before = {r["path"]: (r["blob_sha"], r["content"], r["updated_utc"]) for r in
              conn.execute("SELECT path, blob_sha, content, updated_utc FROM repo_files")}

    # second identical snapshot: nothing re-read or rewritten, everything unchanged
    with conn:
        second = gm.snapshot_repo_files(conn, mirror, remote, run_utc="2099-01-01T00:00:00+00:00")
    assert second["files_stored"] == 0 and second["files_unchanged"] == 2
    after = {r["path"]: (r["blob_sha"], r["content"], r["updated_utc"]) for r in
             conn.execute("SELECT path, blob_sha, content, updated_utc FROM repo_files")}
    assert after == before  # rows untouched INCLUDING updated_utc (no rewrite of unchanged)

    # change one file, re-mirror, snapshot: only that row updates
    repo_builder.commit("src/app.py", "print(2)\n", *DAN, "2026-03-01T12:00:00-08:00", "c")
    gm.ensure_mirror(str(repo_builder.src), mirror)  # fetch --all --prune
    with conn:
        third = gm.snapshot_repo_files(conn, mirror, remote, run_utc="2099-02-02T00:00:00+00:00")
    assert third["files_stored"] == 1 and third["files_unchanged"] == 1

    app = conn.execute(
        "SELECT blob_sha, content, updated_utc FROM repo_files WHERE path='src/app.py'").fetchone()
    assert app["content"].replace("\r\n", "\n") == "print(2)\n"   # new content stored
    assert app["blob_sha"] != before["src/app.py"][0]     # new blob sha
    assert app["updated_utc"] == "2099-02-02T00:00:00+00:00"
    readme = conn.execute(
        "SELECT content, updated_utc FROM repo_files WHERE path='README.md'").fetchone()
    assert readme["content"].replace("\r\n", "\n") == "# One\n"   # untouched
    assert readme["updated_utc"] == before["README.md"][2]


def test_snapshot_excluded_repo_stores_zero_files(tmp_path, repo_builder):
    conn = _db(tmp_path)
    repo_builder.commit("README.md", "# x\n", *DAN, "2026-02-10T12:00:00-08:00", "a")
    repo_builder.commit("src/app.py", "print(1)\n", *DAN, "2026-02-11T12:00:00-08:00", "b")
    mirror = repo_builder.mirror(tmp_path / "m.git")
    # 'signoz' is on the exclusion list -> repo flagged is_excluded=1 -> snapshot stores nothing
    with conn:
        cov = gm.snapshot_repo_files(conn, mirror, "https://github.com/danrichardson/signoz.git")
    assert cov["excluded"] is True
    assert cov["files_stored"] == 0
    assert conn.execute("SELECT COUNT(*) FROM repo_files").fetchone()[0] == 0


# ---------------------------------------------- 7.5 repo_file_versions doc/manifest evolution index
#
# harvest_file_versions walks `git log --all --no-merges --raw --no-abbrev` and indexes every
# DOC/MANIFEST-tier file version (repo_id, path, blob_sha, sha, authored_utc) - NO diff/blob text.
# Deletes add no row; source-tier files are excluded; INSERT OR IGNORE + the 0010 unique index
# make it idempotent (an unchanged file emits no raw line, so no row; a re-run adds nothing).


def _git_in_src(repo_builder, args, date_iso):
    """Run a raw git command in the builder's working tree with Dan's identity/date (for a delete
    commit, which RepoBuilder.commit does not model)."""
    import os
    import subprocess

    env = {
        "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(repo_builder.src), "GIT_TERMINAL_PROMPT": "0",
        "PATH": os.environ.get("PATH", ""),
        "GIT_AUTHOR_NAME": DAN[1], "GIT_AUTHOR_EMAIL": DAN[0],
        "GIT_COMMITTER_NAME": DAN[1], "GIT_COMMITTER_EMAIL": DAN[0],
        "GIT_AUTHOR_DATE": date_iso, "GIT_COMMITTER_DATE": date_iso,
    }
    subprocess.run(["git", *args], cwd=str(repo_builder.src), env=env, check=True,
                   stdin=subprocess.DEVNULL, capture_output=True, text=True)


def test_parse_raw_log_statuses_and_rename():
    a, b, c, d, e, f = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40, "f" * 40)
    zero = "0" * 40
    out = (
        f"{gm.RS}sha1{gm.FS}2026-02-01T00:00:00-08:00\n"
        "\n"  # git's blank separator between the header and the raw block
        f":100644 100644 {a} {b} M\tdocs/readme.md\n"
        f":000000 100644 {zero} {c} A\tpackage.json\n"
        f":100644 000000 {d} {zero} D\told.md\n"
        f":100644 100644 {e} {f} R100\told/name.md\tnew/name.md\n"
        f"{gm.RS}sha2{gm.FS}2026-02-02T00:00:00-08:00\n"
    )
    recs = gm.parse_raw_log(out)
    assert len(recs) == 2
    files = recs[0]["files"]
    assert (files[0]["status"], files[0]["path"], files[0]["blob_sha"]) == ("M", "docs/readme.md", b)
    assert (files[1]["status"], files[1]["path"], files[1]["blob_sha"]) == ("A", "package.json", c)
    # delete: dst is all-zeros, status D (the caller skips it)
    assert (files[2]["status"], files[2]["path"], files[2]["blob_sha"]) == ("D", "old.md", zero)
    # rename/copy: the NEW path is indexed, dst blob is the renamed file's content
    assert (files[3]["status"], files[3]["path"], files[3]["blob_sha"]) == ("R100", "new/name.md", f)
    assert recs[1]["files"] == []  # header-only record (no raw block)


def test_file_versions_indexes_doc_and_manifest_tiers_idempotent(tmp_path, repo_builder):
    conn = _db(tmp_path)
    # README committed then MODIFIED (two versions), a manifest, and a source .py (EXCLUDED tier).
    repo_builder.commit("README.md", "# v1\n", *DAN, "2026-02-10T12:00:00-08:00", "r1")
    repo_builder.commit("README.md", "# v2 changed\n", *DAN, "2026-03-15T12:00:00-08:00", "r2")
    repo_builder.commit("package.json", '{"name":"x"}\n', *DAN, "2026-03-16T12:00:00-08:00", "pkg")
    repo_builder.commit("src/app.py", "print(1)\n", *DAN, "2026-03-17T12:00:00-08:00", "code")
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/foo.git"

    with conn:
        cov = gm.harvest_file_versions(conn, mirror, remote, github_full_name="danrichardson/foo")
    assert cov["covered"] is True and cov["excluded"] is False
    assert cov["versions_added"] == 3

    rows = [(r[0], r[1]) for r in conn.execute(
        "SELECT path, blob_sha FROM repo_file_versions ORDER BY path")]
    paths = [p for p, _ in rows]
    # two README versions (distinct blob shas) + the manifest; the source .py is NOT indexed
    assert paths.count("README.md") == 2
    assert "package.json" in paths
    assert "src/app.py" not in paths
    assert len({b for p, b in rows if p == "README.md"}) == 2  # two distinct content versions
    n_before = conn.execute("SELECT COUNT(*) FROM repo_file_versions").fetchone()[0]
    assert n_before == 3

    # a second harvest with NO changes adds 0 rows (idempotent via the 0010 unique index)
    with conn:
        cov2 = gm.harvest_file_versions(conn, mirror, remote, github_full_name="danrichardson/foo")
    assert cov2["versions_added"] == 0
    assert conn.execute("SELECT COUNT(*) FROM repo_file_versions").fetchone()[0] == n_before


def test_file_versions_deletion_adds_no_row(tmp_path, repo_builder):
    conn = _db(tmp_path)
    repo_builder.commit("NOTES.md", "note\n", *DAN, "2026-02-10T12:00:00-08:00", "add")
    _git_in_src(repo_builder, ["rm", "NOTES.md"], "2026-02-11T12:00:00-08:00")
    _git_in_src(repo_builder, ["commit", "-m", "delete NOTES"], "2026-02-11T12:00:00-08:00")
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/foo.git"

    with conn:
        gm.harvest_file_versions(conn, mirror, remote, github_full_name="danrichardson/foo")
    # exactly ONE row: the ADD version. The delete commit's `D` raw line produced NO row.
    versions = [r[0] for r in conn.execute("SELECT path FROM repo_file_versions")]
    assert versions == ["NOTES.md"]


def test_file_versions_excluded_repo_indexes_nothing(tmp_path, repo_builder):
    conn = _db(tmp_path)
    repo_builder.commit("README.md", "# x\n", *DAN, "2026-02-10T12:00:00-08:00", "a")
    mirror = repo_builder.mirror(tmp_path / "m.git")
    # 'signoz' is excluded -> repo flagged is_excluded=1 -> version index stores nothing
    with conn:
        cov = gm.harvest_file_versions(conn, mirror, "https://github.com/danrichardson/signoz.git")
    assert cov["excluded"] is True
    assert cov["versions_added"] == 0
    assert conn.execute("SELECT COUNT(*) FROM repo_file_versions").fetchone()[0] == 0
