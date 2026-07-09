"""4.1 - worklog web API (docs/WORKFLOW.md Section 7): FastAPI route tests.

Fixture style follows tests/test_cli.py (ticket 18): apply migrations, then hand-insert
authors/repos/commits/tickets/config directly via SQL - the same fixture data (deliberately
chosen so every derived fraction is a clean decimal) is reused here so each route's JSON body
can be checked against worklog.query called directly on the same db, without needing a second
golden-string literal to keep in sync.

Uses FastAPI's TestClient (starlette's client, backed by httpx - NOT pinned in requirements.txt,
same as pytest itself: both are test tooling, not a runtime dep of the shipped app). The db path
is wired to the fixture db via the WORKLOG_DB env var web.py's `_db_path()` reads (see
worklog/web.py's module docstring for why the web app is configured that way rather than argv).
"""

import asyncio
import json

import httpx
from fastapi.testclient import TestClient

from worklog import cli
from worklog import db as dbmod
from worklog import query
from worklog import web


# --------------------------------------------------------------------------- fixture
# Identical in shape to tests/test_cli.py's _fixture_db (same projects/dates/numbers), kept as
# its own copy rather than a shared import - tests/test_query.py and tests/test_cli.py already
# each keep their own local fixture builder rather than sharing one, so this follows the
# established per-test-file pattern instead of introducing a new cross-file dependency.


def _insert_commit(conn, sha, repo, email, date_local, subject="", authored_utc=None,
                    ins=1, dele=0, machines=()):
    authored_utc = authored_utc or (date_local + "T12:00:00+00:00")
    conn.execute(
        "INSERT INTO commits(sha, repo_id, author_email, authored_date_local, authored_utc, "
        "subject, is_merge, insertions, deletions) VALUES (?,?,?,?,?,?,0,?,?)",
        (sha, repo, email, date_local, authored_utc, subject, ins, dele),
    )
    for m in machines:
        conn.execute("INSERT INTO commit_machines(sha, machine) VALUES (?,?)", (sha, m))


def _insert_ticket(conn, ticket_id, project_slug, identifier, title, state="Todo",
                    completed_utc=None, updated_utc="2026-02-01T00:00:00+00:00"):
    conn.execute(
        "INSERT INTO plane_tickets(id, project, identifier, title, state, project_slug, "
        "updated_utc, completed_utc) VALUES (?,?,?,?,?,?,?,?)",
        (ticket_id, project_slug, identifier, title, state, project_slug, updated_utc, completed_utc),
    )


def _fixture_db(tmp_path):
    """pA/pB over 2026-02-02..03 - see tests/test_cli.py's _fixture_db for the full numeric
    derivation (commit/active-day shares, hours blend); the data here is byte-for-byte the same
    construction, just written to a differently-named db file."""
    conn = dbmod.connect(tmp_path / "web.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO repos(repo_id, project_slug, family, is_excluded) VALUES
          ('r_a','pA','famA',0),
          ('r_b','pB','famB',0);
        INSERT INTO config(key, value) VALUES ('hours_factor.2026-02','10.0');
        """
    )
    _insert_commit(conn, "a1", "r_a", "dan@freepdx.com", "2026-02-02",
                    subject="pA: alpha work", authored_utc="2026-02-02T09:00:00+00:00",
                    ins=5, dele=0, machines=("dev-windows",))
    _insert_commit(conn, "a2", "r_a", "dan@freepdx.com", "2026-02-02",
                    subject="pA: alpha more", authored_utc="2026-02-02T15:00:00+00:00",
                    ins=5, dele=0, machines=("dev-mac",))
    _insert_commit(conn, "a3", "r_a", "dan@freepdx.com", "2026-02-03",
                    subject="pA: beta work", authored_utc="2026-02-03T09:00:00+00:00",
                    ins=10, dele=0)
    _insert_commit(conn, "b1", "r_b", "dan@freepdx.com", "2026-02-02",
                    subject="pB: gamma work", authored_utc="2026-02-02T10:00:00+00:00",
                    ins=5, dele=5)
    _insert_commit(conn, "b2", "r_b", "dan@freepdx.com", "2026-02-03",
                    subject="pB: delta work", authored_utc="2026-02-03T10:00:00+00:00",
                    ins=5, dele=5)

    _insert_ticket(conn, "T1", "pA", "PA-1", "pA ticket one", state="Todo", completed_utc=None)
    _insert_ticket(conn, "T2", "pA", "PA-2", "pA ticket two done", state="Done",
                    completed_utc="2026-02-05T00:00:00+00:00", updated_utc="2026-02-05T00:00:00+00:00")
    _insert_ticket(conn, "T3", "pB", "PB-1", "pB ticket one", state="Todo", completed_utc=None)
    conn.commit()
    conn.close()
    return tmp_path / "web.db"


def _client(db_path, monkeypatch):
    monkeypatch.setenv("WORKLOG_DB", str(db_path))
    return TestClient(web.app)


def _query_conn(db_path):
    return dbmod.connect(db_path)


# ------------------------------------------------------------------------------- GET /api/recent


def test_api_recent_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/recent", params={"days": 14})

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.recent(conn, days=14, author="dan")
    finally:
        conn.close()
    assert resp.json() == expected


def test_api_recent_author_filter(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    conn = dbmod.connect(db_path)
    _insert_commit(conn, "e1", "r_a", "collaborator@example.com", "2026-02-02",
                    subject="pA: collab change", authored_utc="2026-02-02T12:00:00+00:00", ins=1)
    conn.commit()
    conn.close()
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/recent", params={"days": 14, "author": "collab"})

    assert resp.status_code == 200
    data = resp.json()
    assert [r["project_slug"] for r in data] == ["pA"]
    assert data[0]["commits"] == 1


# ----------------------------------------------------------------------- GET /api/project/{slug}


def test_api_project_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/project/pA", params={"by": "month"})

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.project(conn, "pA", by="month", since=None, until=None)
    finally:
        conn.close()
    assert resp.json() == expected
    assert resp.json()["buckets"][0]["hours"] == 11.200000000000001


def test_api_project_bad_by_is_400(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/project/pA", params={"by": "fortnight"})

    assert resp.status_code == 400
    assert "unsupported bucket unit" in resp.json()["detail"]


# --------------------------------------------------------------------- GET /api/simultaneous


def test_api_simultaneous_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/simultaneous", params={"by": "month"})

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.simultaneous(conn, by="month", since=None, until=None)
    finally:
        conn.close()
    assert resp.json() == expected


def test_api_simultaneous_bad_by_is_400(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/simultaneous", params={"by": "fortnight"})

    assert resp.status_code == 400


# --------------------------------------------------------------------------------- GET /api/hours


def test_api_hours_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/hours", params={"by": "month"})

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.hours(conn, by="month", project=None)
    finally:
        conn.close()
    assert resp.json() == expected


def test_api_hours_by_project(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/hours", params={"by": "project"})

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.hours(conn, by="project", project=None)
    finally:
        conn.close()
    assert resp.json() == expected


def test_api_hours_bad_by_is_400(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/hours", params={"by": "quarter"})

    assert resp.status_code == 400
    assert "expected 'month' or 'project'" in resp.json()["detail"]


# ------------------------------------------------------------------------------ GET /api/timeline


def test_api_timeline_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/timeline", params={"since": "2026-02-01", "until": "2026-02-28"})

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.timeline(conn, since="2026-02-01", until="2026-02-28")
    finally:
        conn.close()
    assert resp.json() == expected
    buckets = {(r["project_slug"], r["bucket"]) for r in resp.json()}
    assert ("pA", "2026-02-02") in buckets
    assert ("pB", "2026-02-03") in buckets


# -------------------------------------------------------------------------------- GET /api/search


def test_api_search_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/search", params={"q": "beta"})

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.search(conn, "beta")
    finally:
        conn.close()
    assert resp.json() == expected
    assert {c["sha"] for c in resp.json()["commits"]} == {"a3"}


def test_api_search_requires_q(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/api/search")

    assert resp.status_code == 422  # FastAPI's own required-query-param validation


# ------------------------------------------------------------------------------ POST /api/harvest
# Stub out each harvester module's main(argv) the same way tests/test_cli.py's
# _FakeHarvesterModule / _patch_all_sources do, so no real network/SSH/git ever runs. Patching
# cli._SOURCE_MODULES works for the web route too since worklog/web.py's _run_harvest() looks the
# module up from that same dict at call time (`cli._SOURCE_MODULES[name]`), not a copy of it.


class _FakeHarvesterModule:
    def __init__(self, rc=0):
        self.calls: list[list[str]] = []
        self.rc = rc

    def main(self, argv):
        self.calls.append(list(argv))
        return self.rc


def _patch_all_sources(monkeypatch):
    fakes = {name: _FakeHarvesterModule() for name in cli.ALL_SOURCES}
    for name, fake in fakes.items():
        monkeypatch.setitem(cli._SOURCE_MODULES, name, fake)
    return fakes


def test_api_harvest_default_sources_runs_all_four(tmp_path, monkeypatch):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)
    client = _client(db_path, monkeypatch)

    resp = client.post("/api/harvest")

    assert resp.status_code == 200
    body = resp.json()
    assert body["sources"] == cli.ALL_SOURCES
    assert body["ok"] is True
    for name in cli.ALL_SOURCES:
        assert fakes[name].calls == [[str(db_path)]]


def test_api_harvest_sources_and_full_forwarded(tmp_path, monkeypatch):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)
    client = _client(db_path, monkeypatch)

    resp = client.post("/api/harvest", params={"sources": "git", "full": "true"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["sources"] == ["git_mirror", "git_ssh"]
    assert body["full"] is True
    # git_ssh never gets --full (see cli.py's _build_harvest_argv docstring) - the web route
    # reuses that exact function, so the same exception must hold here.
    assert fakes["git_mirror"].calls == [[str(db_path), "--full"]]
    assert fakes["git_ssh"].calls == [[str(db_path)]]
    assert fakes["github"].calls == []
    assert fakes["plane"].calls == []


def test_api_harvest_machines_passed_through_to_git_ssh_only(tmp_path, monkeypatch):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)
    client = _client(db_path, monkeypatch)

    resp = client.post(
        "/api/harvest", params={"sources": "git", "machines": "dev-windows,dev-mac"}
    )

    assert resp.status_code == 200
    assert resp.json()["machines"] == ["dev-windows", "dev-mac"]
    assert fakes["git_mirror"].calls == [[str(db_path)]]
    assert fakes["git_ssh"].calls == [[str(db_path), "--machine", "dev-windows", "--machine", "dev-mac"]]


def test_api_harvest_nonzero_exit_reported_but_still_200(tmp_path, monkeypatch):
    """A harvester failing is a data-level result (rc != 0), not an API-level error - the route
    itself succeeded in dispatching and reporting; the caller inspects `ok`/`results` for
    per-source failure the same way cli.py's cmd_harvest exit code does."""
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)
    fakes["github"].rc = 1
    client = _client(db_path, monkeypatch)

    resp = client.post("/api/harvest", params={"sources": "github,plane"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert {r["source"]: r["ok"] for r in body["results"]} == {"github": False, "plane": True}


def test_api_harvest_unknown_source_is_400(tmp_path, monkeypatch):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)
    client = _client(db_path, monkeypatch)

    resp = client.post("/api/harvest", params={"sources": "svn"})

    assert resp.status_code == 400
    assert "unknown harvest source" in resp.json()["detail"]
    assert all(fake.calls == [] for fake in fakes.values())


def test_api_harvest_json_matches_expected_shape(tmp_path, monkeypatch):
    """POST /api/harvest triggers a harvest run (AC2): end-to-end wiring check with real
    JSON round-trip through TestClient, independent of the more granular tests above."""
    db_path = tmp_path / "h.db"
    _patch_all_sources(monkeypatch)
    client = _client(db_path, monkeypatch)

    resp = client.post("/api/harvest", params={"sources": "plane"})

    assert resp.status_code == 200
    assert json.loads(resp.text) == {
        "sources": ["plane"],
        "machines": [],
        "full": False,
        "results": [{"source": "plane", "rc": 0, "ok": True}],
        "ok": True,
    }


# ------------------------------------------------------------ static mount + connection sharing


def test_static_mount_does_not_shadow_api_routes(tmp_path, monkeypatch):
    """app.mount("/", StaticFiles(..., html=True)) is registered AFTER every /api/* route
    (worklog/web.py's module docstring: "single additive app.mount(...) call at the bottom of
    this module, after every /api/* route"). Hitting an /api/* route, the SPA shell, and a
    static asset in the same TestClient session guards that ordering: StaticFiles(html=True)
    would otherwise happily intercept /api/* paths (404, or worse, silently serve index.html)
    if it were ever mounted first or broadened."""
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    api_resp = client.get("/api/recent", params={"days": 14})
    assert api_resp.status_code == 200
    assert api_resp.headers["content-type"].startswith("application/json")

    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "text/html" in root_resp.headers["content-type"]

    asset_resp = client.get("/js/charts.js")
    assert asset_resp.status_code == 200
    assert "javascript" in asset_resp.headers["content-type"]


def test_get_conn_survives_concurrent_requests(tmp_path, monkeypatch):
    """Regression test for the check_same_thread=False fix (worklog/db.py's connect() docstring,
    worklog/web.py's get_conn() docstring). A sync-def route's dependency setup, route body, and
    yield-teardown are dispatched by FastAPI/anyio as separate run_in_threadpool calls that are
    not guaranteed to land on the same OS thread. With sqlite3's default check_same_thread=True,
    a burst of genuinely concurrent requests intermittently 500s with sqlite3.ProgrammingError on
    conn.close() ("created in thread X, this is thread Y") - verified by hand: temporarily
    reverting get_conn() to drop check_same_thread=False and re-running this test reliably
    reproduces that exact exception within the 40-request burst below. Uses httpx's ASGI
    transport + asyncio.gather directly (not TestClient, which serializes requests) so the
    concurrency is real, not simulated."""
    db_path = _fixture_db(tmp_path)
    monkeypatch.setenv("WORKLOG_DB", str(db_path))

    async def _run():
        transport = httpx.ASGITransport(app=web.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

            async def hit():
                resp = await client.get("/api/recent", params={"days": 14})
                return resp.status_code

            return await asyncio.gather(*[hit() for _ in range(40)])

    statuses = asyncio.run(_run())

    assert statuses == [200] * 40
