from urllib.parse import parse_qs, urlparse

from worklog import config as configmod
from worklog import db as dbmod
from worklog import harvest_github as gh
from worklog import seed as seedmod


def _db(tmp_path):
    cfg = configmod.load()
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, cfg)
    return conn, cfg


class FakeGitHub:
    def __init__(self):
        self.tokens = []
        self.lang_calls = {}   # full_name -> number of /languages fetches
        self.repos = {
            "/user/repos": [],
            "/users/danrichardson/repos": [
                {
                    "name": "latticeflow",
                    "full_name": "danrichardson/latticeflow",
                    "clone_url": "https://github.com/danrichardson/latticeflow.git",
                    "fork": False,
                    "language": "Python",
                    "owner": {"login": "danrichardson"},
                },
            ],
            "/orgs/ThroughlineTech/repos": [
                {
                    "name": "throughlinetech",
                    "full_name": "ThroughlineTech/throughlinetech",
                    "clone_url": "https://github.com/ThroughlineTech/throughlinetech.git",
                    "fork": False,
                    "language": None,
                    "owner": {"login": "ThroughlineTech"},
                },
            ],
        }

    def __call__(self, url, token):
        self.tokens.append(token)
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        path = parsed.path
        if path in self.repos:
            assert qs["per_page"] == ["100"]
            return self.repos[path]
        if path.endswith("/languages"):
            full = path.removeprefix("/repos/").removesuffix("/languages")
            self.lang_calls[full] = self.lang_calls.get(full, 0) + 1
            if full == "danrichardson/latticeflow":
                return {"Python": 200, "Shell": 20}
            if full == "ThroughlineTech/throughlinetech":
                return {"TypeScript": 300, "CSS": 50}
        if path.endswith("/pulls"):
            assert qs["per_page"] == ["100"]
            full = path.removeprefix("/repos/").removesuffix("/pulls")
            assert qs["state"] == ["all"]
            if full == "danrichardson/latticeflow":
                return [
                    {
                        "number": 5,
                        "title": "Add flow",
                        "body": "This PR adds the flow engine.",
                        "user": {"login": "danrichardson"},
                        "state": "closed",
                        "created_at": "2026-07-01T00:00:00Z",
                        "updated_at": "2026-07-02T00:00:00Z",
                        "merged_at": "2026-07-02T00:00:00Z",
                        "closed_at": "2026-07-02T00:00:00Z",
                        "html_url": "https://github.com/danrichardson/latticeflow/pull/5",
                    },
                ]
            return []
        if path.endswith("/issues"):
            assert qs["per_page"] == ["100"]
            full = path.removeprefix("/repos/").removesuffix("/issues")
            assert qs["state"] == ["all"]
            if full == "danrichardson/latticeflow":
                return [
                    {
                        "number": 9,
                        "title": "Real issue",
                        "body": "Steps to reproduce the bug.",
                        "user": {"login": "danrichardson"},
                        "state": "open",
                        "created_at": "2026-07-03T00:00:00Z",
                        "updated_at": "2026-07-03T00:00:00Z",
                        "closed_at": None,
                        "html_url": "https://github.com/danrichardson/latticeflow/issues/9",
                    },
                    {
                        "number": 5,
                        "title": "PR issue shadow",
                        "pull_request": {"url": "x"},
                    },
                ]
            return []
        if path.endswith("/tags"):
            assert qs["per_page"] == ["100"]
            full = path.removeprefix("/repos/").removesuffix("/tags")
            if full == "danrichardson/latticeflow":
                return [
                    {
                        "name": "v1.0",
                        "commit": {"sha": "abc123"},
                        "html_url": "https://github.com/danrichardson/latticeflow/tree/v1.0",
                    },
                ]
            return []
        if path.endswith("/releases"):
            assert qs["per_page"] == ["100"]
            full = path.removeprefix("/repos/").removesuffix("/releases")
            if full == "danrichardson/latticeflow":
                return [
                    {
                        "tag_name": "v1.0",
                        "name": "Version 1.0",
                        "body": "First public release.",
                        "published_at": "2026-07-04T00:00:00Z",
                        "html_url": "https://github.com/danrichardson/latticeflow/releases/tag/v1.0",
                    },
                    {
                        "tag_name": "v0.9-milestone",
                        "name": "Milestone",
                        "body": "Internal milestone marker.",
                        "published_at": "2026-06-01T00:00:00Z",
                        "html_url": "https://github.com/danrichardson/latticeflow/releases/tag/v0.9-milestone",
                    },
                ]
            return []
        return []


def test_github_harvest_enriches_repos_prs_and_non_pr_issues(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakeGitHub()

    counts = gh.harvest(conn, cfg, "token", fetch_json=fake)

    assert counts == {"repos": 2, "prs": 1, "issues": 1, "tags": 3}
    assert set(fake.tokens) == {"token"}

    repos = {r["github_full_name"]: r for r in conn.execute(
        "SELECT github_full_name, repo_id, project_slug, primary_language, is_fork "
        "FROM repos WHERE github_full_name IS NOT NULL")}
    assert repos["danrichardson/latticeflow"]["repo_id"] == "github.com/danrichardson/latticeflow"
    assert repos["danrichardson/latticeflow"]["project_slug"] == "latticeflow"
    assert repos["danrichardson/latticeflow"]["primary_language"] == "Python"
    assert repos["ThroughlineTech/throughlinetech"]["project_slug"] == "throughlinetech-site"
    assert repos["ThroughlineTech/throughlinetech"]["primary_language"] == "TypeScript"

    pr = conn.execute("SELECT * FROM github_prs").fetchone()
    assert pr["number"] == 5
    assert pr["author"] == "danrichardson"
    assert pr["merged_utc"] == "2026-07-02T00:00:00+00:00"

    issue = conn.execute("SELECT * FROM github_issues").fetchone()
    assert issue["number"] == 9
    assert issue["title"] == "Real issue"


def test_github_harvest_is_idempotent(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakeGitHub()

    gh.harvest(conn, cfg, "token", fetch_json=fake)
    gh.harvest(conn, cfg, "token", fetch_json=fake)

    assert conn.execute("SELECT COUNT(*) FROM repos WHERE github_full_name IS NOT NULL"
                        ).fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM github_prs").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM github_issues").fetchone()[0] == 1


def test_github_incremental_skips_language_refetch(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakeGitHub()

    gh.harvest(conn, cfg, "token", fetch_json=fake)
    assert fake.lang_calls["danrichardson/latticeflow"] == 1  # fetched on first harvest

    gh.harvest(conn, cfg, "token", fetch_json=fake)
    # repo already has a high-water -> language is NOT refetched on the incremental run.
    assert fake.lang_calls["danrichardson/latticeflow"] == 1
    assert conn.execute("SELECT COUNT(*) FROM github_prs").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM github_issues").fetchone()[0] == 1


def test_github_full_refetches_languages(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakeGitHub()

    gh.harvest(conn, cfg, "token", fetch_json=fake)
    gh.harvest(conn, cfg, "token", fetch_json=fake, full=True)

    # --full ignores the high-water and refetches languages.
    assert fake.lang_calls["danrichardson/latticeflow"] == 2
    assert conn.execute("SELECT COUNT(*) FROM github_prs").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM github_issues").fetchone()[0] == 1


def test_github_harvest_stores_pr_and_issue_bodies(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakeGitHub()

    gh.harvest(conn, cfg, "token", fetch_json=fake)

    pr_body = conn.execute("SELECT body FROM github_prs WHERE number=5").fetchone()[0]
    assert pr_body == "This PR adds the flow engine."
    issue_body = conn.execute("SELECT body FROM github_issues WHERE number=9").fetchone()[0]
    assert issue_body == "Steps to reproduce the bug."


def test_github_harvest_stores_tags_and_releases(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakeGitHub()

    gh.harvest(conn, cfg, "token", fetch_json=fake)

    repo_id = "github.com/danrichardson/latticeflow"
    rows = {r["name"]: r for r in conn.execute(
        "SELECT name, target_sha, created_utc, is_release, release_name, release_body, url "
        "FROM github_tags WHERE repo_id=?", (repo_id,))}

    # A tag and the release sharing its name collapse onto ONE row (is_release=1) that keeps
    # the tag's target_sha and gains the release fields.
    assert set(rows) == {"v1.0", "v0.9-milestone"}
    v1 = rows["v1.0"]
    assert v1["is_release"] == 1
    assert v1["target_sha"] == "abc123"
    assert v1["release_name"] == "Version 1.0"
    assert v1["release_body"] == "First public release."
    assert v1["created_utc"] == "2026-07-04T00:00:00+00:00"

    # A release-only tag_name (no matching lightweight tag) still lands, is_release=1.
    milestone = rows["v0.9-milestone"]
    assert milestone["is_release"] == 1
    assert milestone["release_body"] == "Internal milestone marker."
    assert milestone["target_sha"] is None

    # Re-harvest is idempotent: same rows, no duplicates, is_release not reset.
    gh.harvest(conn, cfg, "token", fetch_json=fake)
    assert conn.execute("SELECT COUNT(*) FROM github_tags WHERE repo_id=?",
                        (repo_id,)).fetchone()[0] == 2
    assert conn.execute(
        "SELECT is_release FROM github_tags WHERE repo_id=? AND name='v1.0'",
        (repo_id,)).fetchone()[0] == 1
