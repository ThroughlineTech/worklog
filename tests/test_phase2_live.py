"""Phase 2 LIVE gate - asserts the Plane + GitHub harvesters populated real tables.

Skipped unless WORKLOG_PHASE2_DB points at a db produced by a real hub harvest:

    python3 -m worklog.harvest_plane  $WORKLOG_PHASE2_DB --full
    python3 -m worklog.harvest_github $WORKLOG_PHASE2_DB --full
    WORKLOG_PHASE2_DB=... python3 -m pytest -q tests/test_phase2_live.py

Mirrors tests/test_oracle_gate.py::test_live_oracle_gate: the hermetic suite validates the
harvest LOGIC against mocked transports; this is the only layer that proves the real API
contract (endpoint names, token scope, activity availability). See docs/PHASE2-GATE.md.
"""

import os

import pytest

from worklog import db as dbmod

LIVE_DB = os.environ.get("WORKLOG_PHASE2_DB")

pytestmark = pytest.mark.skipif(
    not LIVE_DB,
    reason="set WORKLOG_PHASE2_DB to a real hub Plane+GitHub harvest to run the Phase 2 gate")


@pytest.fixture(scope="module")
def conn():
    c = dbmod.connect(LIVE_DB)
    yield c
    c.close()


def _count(conn, sql):
    return conn.execute(sql).fetchone()[0]


def test_plane_projects_and_tickets_populated(conn):
    projects = _count(conn, "SELECT COUNT(DISTINCT project) FROM plane_tickets")
    tickets = _count(conn, "SELECT COUNT(*) FROM plane_tickets")
    assert projects >= 1, "no Plane projects enumerated - check the work-item endpoint/token"
    assert tickets > 0, "plane_tickets empty - AC 'plane_tickets populated' unmet"


def test_plane_tickets_have_core_fields(conn):
    # identifier + title + state are the minimum a real work item must carry.
    complete = _count(
        conn,
        "SELECT COUNT(*) FROM plane_tickets "
        "WHERE identifier IS NOT NULL AND title IS NOT NULL AND state IS NOT NULL")
    assert complete > 0


def test_plane_project_slug_mapping_is_reported(conn):
    # Not a hard failure: unmapped projects are allowed, but surface them so worklog.toml
    # [plane.project_slugs] can be completed (see docs/PHASE2-GATE.md).
    unmapped = [r[0] for r in conn.execute(
        "SELECT DISTINCT project FROM plane_tickets WHERE project_slug IS NULL")]
    mapped = _count(conn, "SELECT COUNT(*) FROM plane_tickets WHERE project_slug IS NOT NULL")
    assert mapped > 0, "no Plane ticket mapped to a project_slug"
    if unmapped:
        print(f"UNMAPPED Plane projects (add to [plane.project_slugs]): {unmapped}")


def test_github_repos_enriched(conn):
    repos = _count(conn, "SELECT COUNT(*) FROM repos WHERE github_full_name IS NOT NULL")
    with_lang = _count(
        conn,
        "SELECT COUNT(*) FROM repos "
        "WHERE github_full_name IS NOT NULL AND primary_language IS NOT NULL")
    assert repos > 0, "no repos enriched from GitHub - check the PAT scope"
    assert with_lang > 0, "no primary_language set - languages endpoint likely failed"


def test_github_prs_and_issues_populated(conn):
    prs = _count(conn, "SELECT COUNT(*) FROM github_prs")
    issues = _count(conn, "SELECT COUNT(*) FROM github_issues")
    assert prs + issues > 0, "github_prs and github_issues both empty across all accounts"


def test_highwater_marks_recorded(conn):
    # Proves the incremental machinery actually engaged on the live run.
    sources = {r[0] for r in conn.execute(
        "SELECT DISTINCT source FROM harvest_highwater")}
    assert {"plane", "github"} & sources, "no plane/github high-water marks were recorded"
