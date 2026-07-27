"""1.1 - reference tables seed correctly from worklog.toml (Section 4 seed data)."""

from worklog import config as configmod
from worklog import db as dbmod
from worklog import seed as seedmod


def _seeded(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, configmod.load())
    return conn


def test_authors_dan_primary_collaborator_separate(tmp_path):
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


def test_projects_carry_display_name_domain_status(tmp_path):
    conn = _seeded(tmp_path)
    row = conn.execute(
        "SELECT display_name, domain, status FROM projects WHERE project_slug='rejog-ios'"
    ).fetchone()
    assert row[0] == "Rejog / Bear Witness iOS"
    assert row[1] == "iOS capture/safety"
    assert row[2] == "active"
    # status values other than the old hardcoded "active" survive
    assert conn.execute(
        "SELECT status FROM projects WHERE project_slug='throughlinetech-site'"
    ).fetchone()[0] == "shipped"
    assert conn.execute(
        "SELECT status FROM projects WHERE project_slug='sidefire'"
    ).fetchone()[0] == "archived"


def test_report_groups_seeded(tmp_path):
    conn = _seeded(tmp_path)
    ai = [r[0] for r in conn.execute(
        "SELECT project_slug FROM report_groups WHERE group_slug='ai-agent-infrastructure' "
        "ORDER BY ordinal")]
    assert "latticeflow" in ai and "claude-intercom" in ai
    web = {r[0] for r in conn.execute(
        "SELECT project_slug FROM report_groups WHERE group_slug='web-edge-products'")}
    assert {"theimagedepot", "codenoscopy", "openbaseline"} <= web


def test_report_groups_idempotent(tmp_path):
    conn = _seeded(tmp_path)
    before = conn.execute("SELECT COUNT(*) FROM report_groups").fetchone()[0]
    seedmod.seed(conn, configmod.load())  # re-seed
    after = conn.execute("SELECT COUNT(*) FROM report_groups").fetchone()[0]
    assert before == after  # stable count, no duplicate group rows


def test_reseed_preserves_profile_written_description(tmp_path):
    """Ticket 52 (7.4): _seed_projects now COALESCEs description, so a NULL from worklog.toml does
    NOT wipe a description written by the profile generator. seed runs at the top of EVERY
    harvester main(), so a plain excluded.description would re-NULL the profile blurb each harvest.
    A NON-None toml description still wins (the seed stays source of truth when it has one)."""
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    cfg_no_desc = {"projects": [{"slug": "pX", "display_name": "Project X"}]}  # description absent
    with conn:
        seedmod._seed_projects(conn, cfg_no_desc)

    # the profile generator writes a description
    conn.execute("UPDATE projects SET description=? WHERE project_slug='pX'", ("profile blurb",))
    conn.commit()

    # re-seed with a NULL toml description must NOT wipe it
    with conn:
        seedmod._seed_projects(conn, cfg_no_desc)
    assert conn.execute(
        "SELECT description FROM projects WHERE project_slug='pX'"
    ).fetchone()[0] == "profile blurb"

    # a NON-None toml description still wins (seed remains authoritative when it provides one)
    cfg_with_desc = {"projects": [{"slug": "pX", "display_name": "Project X", "description": "toml desc"}]}
    with conn:
        seedmod._seed_projects(conn, cfg_with_desc)
    assert conn.execute(
        "SELECT description FROM projects WHERE project_slug='pX'"
    ).fetchone()[0] == "toml desc"
    conn.close()
