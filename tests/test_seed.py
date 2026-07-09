"""1.1 - reference tables seed correctly from worklog.toml (Section 4 seed data)."""

from worklog import config as configmod
from worklog import db as dbmod
from worklog import seed as seedmod


def _seeded(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, configmod.load())
    return conn


def test_authors_dan_primary_collab_separate(tmp_path):
    conn = _seeded(tmp_path)
    primary = {r[0] for r in conn.execute(
        "SELECT email FROM authors WHERE is_primary=1")}
    assert primary == {
        "dan@throughlinetech.net", "dan@throughlinetech.net",
        "dev@throughlinetech.net", "dan@freepdx.com",
    }
    collab = conn.execute(
        "SELECT is_primary, canonical_name FROM authors WHERE email='collaborator@example.com'"
    ).fetchone()
    assert collab is not None and collab[0] == 0  # collaborator, NOT credited to Dan
    assert collab[1] == "Alex Collaborator"


def test_projects_and_resolver_seeded(tmp_path):
    conn = _seeded(tmp_path)
    slugs = {r[0] for r in conn.execute("SELECT project_slug FROM projects")}
    assert {"rejog-ios", "latticeflow", "tradetrack2", "loomwork", "infra-tooling"} <= slugs
    # resolver maps a known repo pattern to its project
    got = conn.execute(
        "SELECT project_slug FROM repo_resolver WHERE pattern='rejog-ios'").fetchone()
    assert got[0] == "rejog-ios"
    tools = conn.execute(
        "SELECT project_slug FROM repo_resolver WHERE pattern='Tools/*'").fetchone()
    assert tools[0] == "infra-tooling"


def test_exclusion_list_seeded(tmp_path):
    conn = _seeded(tmp_path)
    patterns = {r[0] for r in conn.execute("SELECT pattern FROM repo_exclude")}
    for p in ["rtk", "clarp", "claude-heartbeat", "ntfy", "signoz", "youtube-dl",
              "mcp-intercom-client", "smoketests/*", "stmac", "survey-smoketest7"]:
        assert p in patterns


def test_config_has_local_tz_and_hours_factors(tmp_path):
    conn = _seeded(tmp_path)
    cfg = dict(conn.execute("SELECT key, value FROM config"))
    assert cfg["local_tz"] == "America/Los_Angeles"
    assert cfg["hours_factor.2026-02"] == "7.0"
    assert cfg["hours_factor.2026-06"] == "8.0"
    assert "hours_factor.2026-01" not in cfg  # Jan intentionally has no factor


def test_seed_is_idempotent(tmp_path):
    conn = _seeded(tmp_path)
    before = conn.execute("SELECT COUNT(*) FROM repo_resolver").fetchone()[0]
    seedmod.seed(conn, configmod.load())  # re-seed
    after = conn.execute("SELECT COUNT(*) FROM repo_resolver").fetchone()[0]
    assert before == after  # no duplicate rows
