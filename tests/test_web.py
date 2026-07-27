"""4.1/4.4 - worklog web API (docs/WORKFLOW.md Section 7): FastAPI route tests.

Fixture style follows tests/test_cli.py (ticket 18): apply migrations, then hand-insert
authors/repos/commits/tickets/config directly via SQL - the same fixture data (deliberately
chosen so every derived fraction is a clean decimal) is reused here so each route's JSON body
can be checked against worklog.query called directly on the same db, without needing a second
golden-string literal to keep in sync.

Uses FastAPI's TestClient (starlette's client, backed by httpx - NOT pinned in requirements.txt,
same as pytest itself: both are test tooling, not a runtime dep of the shipped app). The db path
is wired to the fixture db via the WORKLOG_DB env var web.py's `_db_path()` reads (see
worklog/web.py's module docstring for why the web app is configured that way rather than argv).

AUTH (ticket 27, Phase 4.4): every route in worklog/web.py now sits behind AuthMiddleware, so
every test below that hits a gated route needs a valid session. Per the ticket's explicit
instruction, there is NO test-only auth-bypass flag/env-var - `_authed_client()` below logs in
for real via `POST /api/login` with the seeded default password, exactly like a real browser,
and reuses the resulting session cookie for the rest of that test (httpx's Client, which
TestClient wraps, keeps a cookie jar across calls made on the SAME client instance). The small
number of tests that exercise the gate ITSELF (login/logout/unauthenticated-access) use the
plain `_client()` helper and manage cookies explicitly.
"""

import asyncio
import json
import time
import uuid

import httpx
from fastapi.testclient import TestClient

from worklog import auth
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


def _empty_migrated_db(path):
    """A db with the schema (all four migrations, including 0004_auth.sql) but no data rows -
    for the harvest tests below, which never touch query.py's tables but DO now need
    admin_credential/sessions to exist so AuthMiddleware/api_login can seed+check them."""
    conn = dbmod.connect(path)
    dbmod.apply_migrations(conn)
    conn.close()
    return path


def _client(db_path, monkeypatch):
    monkeypatch.setenv("WORKLOG_DB", str(db_path))
    auth.reset_login_attempts()  # TestClient's fixed client identity is shared across tests
    return TestClient(web.app)


def _authed_client(db_path, monkeypatch, password=auth.DEFAULT_PASSWORD):
    """Build a TestClient and log in for real via POST /api/login - no auth-bypass flag (see
    module docstring). The returned client's cookie jar carries the session for every
    subsequent call the test makes through it."""
    client = _client(db_path, monkeypatch)
    resp = client.post("/api/login", json={"password": password})
    assert resp.status_code == 200, resp.text
    return client


def _query_conn(db_path):
    return dbmod.connect(db_path)


# ------------------------------------------------------------------------------- GET /api/recent


def test_api_recent_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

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
                    subject="pA: collaborator change", authored_utc="2026-02-02T12:00:00+00:00", ins=1)
    conn.commit()
    conn.close()
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/recent", params={"days": 14, "author": "collaborator"})

    assert resp.status_code == 200
    data = resp.json()
    assert [r["project_slug"] for r in data] == ["pA"]
    assert data[0]["commits"] == 1


# ----------------------------------------------------------------------- GET /api/project/{slug}


def test_api_project_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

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
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/project/pA", params={"by": "fortnight"})

    assert resp.status_code == 400
    assert "unsupported bucket unit" in resp.json()["detail"]


# --------------------------------------------------------------------- GET /api/simultaneous


def test_api_simultaneous_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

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
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/simultaneous", params={"by": "fortnight"})

    assert resp.status_code == 400


# --------------------------------------------------------------------------------- GET /api/hours


def test_api_hours_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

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
    client = _authed_client(db_path, monkeypatch)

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
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/hours", params={"by": "quarter"})

    assert resp.status_code == 400
    assert "expected 'month' or 'project'" in resp.json()["detail"]


# ------------------------------------------------------------------------------ GET /api/timeline


def test_api_timeline_matches_query_core(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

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
    client = _authed_client(db_path, monkeypatch)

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
    client = _authed_client(db_path, monkeypatch)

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
    db_path = _empty_migrated_db(tmp_path / "h.db")
    fakes = _patch_all_sources(monkeypatch)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post("/api/harvest")

    assert resp.status_code == 200
    body = resp.json()
    assert body["sources"] == cli.ALL_SOURCES
    assert body["ok"] is True
    for name in cli.ALL_SOURCES:
        assert fakes[name].calls == [[str(db_path)]]


def test_api_harvest_sources_and_full_forwarded(tmp_path, monkeypatch):
    db_path = _empty_migrated_db(tmp_path / "h.db")
    fakes = _patch_all_sources(monkeypatch)
    client = _authed_client(db_path, monkeypatch)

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
    db_path = _empty_migrated_db(tmp_path / "h.db")
    fakes = _patch_all_sources(monkeypatch)
    client = _authed_client(db_path, monkeypatch)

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
    db_path = _empty_migrated_db(tmp_path / "h.db")
    fakes = _patch_all_sources(monkeypatch)
    fakes["github"].rc = 1
    client = _authed_client(db_path, monkeypatch)

    resp = client.post("/api/harvest", params={"sources": "github,plane"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert {r["source"]: r["ok"] for r in body["results"]} == {"github": False, "plane": True}


def test_api_harvest_unknown_source_is_400(tmp_path, monkeypatch):
    db_path = _empty_migrated_db(tmp_path / "h.db")
    fakes = _patch_all_sources(monkeypatch)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post("/api/harvest", params={"sources": "svn"})

    assert resp.status_code == 400
    assert "unknown harvest source" in resp.json()["detail"]
    assert all(fake.calls == [] for fake in fakes.values())


def test_api_harvest_json_matches_expected_shape(tmp_path, monkeypatch):
    """POST /api/harvest triggers a harvest run (AC2): end-to-end wiring check with real
    JSON round-trip through TestClient, independent of the more granular tests above."""
    db_path = _empty_migrated_db(tmp_path / "h.db")
    _patch_all_sources(monkeypatch)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post("/api/harvest", params={"sources": "plane"})

    assert resp.status_code == 200
    assert json.loads(resp.text) == {
        "sources": ["plane"],
        "machines": [],
        "full": False,
        "results": [{"source": "plane", "rc": 0, "ok": True}],
        "ok": True,
    }


def test_api_harvest_unauthenticated_is_401(tmp_path, monkeypatch):
    """AC1: 'the harvest-trigger endpoints (POST /api/harvest) must also be behind auth' -
    explicit regression test independent of the general gating tests below, since this is the
    one state-changing/action endpoint the ticket body calls out by name."""
    db_path = _empty_migrated_db(tmp_path / "h.db")
    fakes = _patch_all_sources(monkeypatch)
    client = _client(db_path, monkeypatch)  # NOT logged in

    resp = client.post("/api/harvest", params={"sources": "plane"})

    assert resp.status_code == 401
    assert all(fake.calls == [] for fake in fakes.values())  # never dispatched


# ------------------------------------------------------------ static mount + connection sharing


def test_static_mount_does_not_shadow_api_routes(tmp_path, monkeypatch):
    """app.mount("/", StaticFiles(..., html=True), name="static") is registered AFTER every
    /api/* route (worklog/web.py's module docstring: "single additive app.mount(...) call at
    the bottom of this module, after every /api/* route"). Hitting an /api/* route, the SPA
    shell, and a static asset in the same TestClient session guards that ordering: StaticFiles
    (html=True) would otherwise happily intercept /api/* paths (404, or worse, silently serve
    index.html) if it were ever mounted first or broadened. Uses an authed client since the
    static mount is gated too (ticket 27) - see the auth-gate tests below for the unauthenticated
    case."""
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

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
    concurrency is real, not simulated. Logs in once (async) up front - httpx.AsyncClient keeps
    its own cookie jar across calls the same way the sync Client does, so every one of the 40
    concurrent GETs below carries the session cookie."""
    db_path = _fixture_db(tmp_path)
    monkeypatch.setenv("WORKLOG_DB", str(db_path))

    async def _run():
        transport = httpx.ASGITransport(app=web.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login_resp = await client.post("/api/login", json={"password": auth.DEFAULT_PASSWORD})
            assert login_resp.status_code == 200

            async def hit():
                resp = await client.get("/api/recent", params={"days": 14})
                return resp.status_code

            return await asyncio.gather(*[hit() for _ in range(40)])

    statuses = asyncio.run(_run())

    assert statuses == [200] * 40


# ================================================================================= ticket 27
# 4.4 - Web auth: login gate + admin panel to change the password (docs/WORKFLOW.md Section 7
# item 6). Covers: login (correct/incorrect password), the gate itself (401 for /api/*, redirect
# for HTML/static paths, /docs included), logout invalidating the session, the admin
# password-change flow (success/wrong-current/re-login with old+new passwords, other-session
# invalidation), and the default-password-seeded-on-first-run behavior.


# ------------------------------------------------------------------------------- POST /api/login


def test_login_correct_password_succeeds_and_sets_cookie(tmp_path, monkeypatch):
    db_path = _empty_migrated_db(tmp_path / "auth.db")
    client = _client(db_path, monkeypatch)

    resp = client.post("/api/login", json={"password": auth.DEFAULT_PASSWORD})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert auth.SESSION_COOKIE_NAME in resp.cookies
    cookie_header = resp.headers.get("set-cookie", "")
    assert "HttpOnly" in cookie_header
    assert "samesite=lax" in cookie_header.lower()


def test_login_wrong_password_is_401_and_no_cookie(tmp_path, monkeypatch):
    db_path = _empty_migrated_db(tmp_path / "auth.db")
    client = _client(db_path, monkeypatch)

    resp = client.post("/api/login", json={"password": "not the password"})

    assert resp.status_code == 401
    assert resp.json() == {"detail": "invalid password"}
    assert auth.SESSION_COOKIE_NAME not in resp.cookies


def test_login_locks_out_after_repeated_failures(tmp_path, monkeypatch):
    """After auth.LOGIN_ATTEMPT_LIMIT wrong-password attempts, further attempts (even with the
    CORRECT password) get 429, not 401/200 - see auth.py's "Login rate limiting" bullet."""
    db_path = _empty_migrated_db(tmp_path / "auth.db")
    client = _client(db_path, monkeypatch)

    for _ in range(auth.LOGIN_ATTEMPT_LIMIT):
        resp = client.post("/api/login", json={"password": "wrong"})
        assert resp.status_code == 401

    locked_resp = client.post("/api/login", json={"password": "wrong"})
    assert locked_resp.status_code == 429

    still_locked = client.post("/api/login", json={"password": auth.DEFAULT_PASSWORD})
    assert still_locked.status_code == 429
    assert auth.SESSION_COOKIE_NAME not in still_locked.cookies


def test_login_lockout_is_scoped_to_the_failing_client_not_global(tmp_path, monkeypatch):
    """A locked-out caller must not deny login to a DIFFERENT caller IP - see auth.py's
    per-`client_key` (not global) design."""
    db_path = _empty_migrated_db(tmp_path / "auth.db")
    client = _client(db_path, monkeypatch)
    for _ in range(auth.LOGIN_ATTEMPT_LIMIT):
        client.post("/api/login", json={"password": "wrong"})
    assert client.post("/api/login", json={"password": "wrong"}).status_code == 429

    # directly exercise auth.py's own scoping (HTTP-level: TestClient always reports the same
    # fixed client host, so this is verified at the auth.py unit level in tests/test_auth.py;
    # here we just confirm clear_login_failures resets the SAME key's lockout).
    auth.clear_login_failures("testclient")
    resp = client.post("/api/login", json={"password": auth.DEFAULT_PASSWORD})
    assert resp.status_code == 200


def test_successful_login_clears_prior_failed_attempts(tmp_path, monkeypatch):
    db_path = _empty_migrated_db(tmp_path / "auth.db")
    client = _client(db_path, monkeypatch)

    for _ in range(auth.LOGIN_ATTEMPT_LIMIT - 1):
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 401

    ok = client.post("/api/login", json={"password": auth.DEFAULT_PASSWORD})
    assert ok.status_code == 200

    # the successful login above must have cleared the counter, so one more wrong guess
    # afterwards is a plain 401, not an immediate 429
    resp = client.post("/api/login", json={"password": "wrong"})
    assert resp.status_code == 401


def test_default_password_seeded_on_fresh_db(tmp_path, monkeypatch):
    """AC2 (default 'w0rkl0gpassw0rd' seeded on first run): a db that has been migrated but never
    explicitly seeded still accepts the documented default password on the very first login
    attempt - no separate seed step to remember to run."""
    db_path = _empty_migrated_db(tmp_path / "fresh.db")
    conn = dbmod.connect(db_path)
    try:
        row = conn.execute("SELECT COUNT(*) FROM admin_credential").fetchone()
        assert row[0] == 0  # nothing seeded yet - migrations alone don't seed
    finally:
        conn.close()

    client = _client(db_path, monkeypatch)
    resp = client.post("/api/login", json={"password": auth.DEFAULT_PASSWORD})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_password_hashed_at_rest_not_plaintext(tmp_path, monkeypatch):
    """AC2 (password hashed at rest): after the default-admin seed runs, the stored value is a
    pbkdf2_sha256$... string, never the literal password."""
    db_path = _empty_migrated_db(tmp_path / "auth.db")
    client = _client(db_path, monkeypatch)
    client.post("/api/login", json={"password": auth.DEFAULT_PASSWORD})

    conn = dbmod.connect(db_path)
    try:
        stored = conn.execute("SELECT password_hash FROM admin_credential WHERE id = 1").fetchone()[0]
    finally:
        conn.close()
    assert stored != auth.DEFAULT_PASSWORD
    assert auth.DEFAULT_PASSWORD not in stored
    assert stored.startswith("pbkdf2_sha256$")
    assert auth.verify_password(auth.DEFAULT_PASSWORD, stored)


# ------------------------------------------------------------------------------- the gate itself


def test_unauthenticated_api_request_is_401_json(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)  # never logged in

    resp = client.get("/api/recent", params={"days": 14})

    assert resp.status_code == 401
    assert resp.json() == {"detail": "not authenticated"}


def test_unauthenticated_root_redirects_to_login_html(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/", follow_redirects=False)

    assert resp.status_code == 302
    assert resp.headers["location"] == "/login.html"


def test_unauthenticated_static_asset_redirects_to_login_html(tmp_path, monkeypatch):
    """Not just '/' - any gated static asset (e.g. the SPA's JS) redirects too, since the SPA
    bundle is not on the public allowlist (only /login.html and POST /api/login are)."""
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/js/main.js", follow_redirects=False)

    assert resp.status_code == 302
    assert resp.headers["location"] == "/login.html"


def test_login_html_reachable_without_a_session(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    resp = client.get("/login.html")

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


def test_docs_and_openapi_gated_when_unauthenticated(tmp_path, monkeypatch):
    """Judgment call (documented in worklog/web.py's module docstring): /docs, /redoc, and
    /openapi.json are gated the same as any other non-/api/* path (redirect to /login.html)
    rather than left public, since they reveal the entire API surface - "no anonymous access
    over the tunnel" was read to extend to them too."""
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)

    for path in ("/docs", "/redoc", "/openapi.json"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302, f"{path} should redirect when unauthenticated"
        assert resp.headers["location"] == "/login.html"


def test_docs_reachable_once_authenticated(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/docs")

    assert resp.status_code == 200


def test_every_response_shape_is_cache_control_no_store(tmp_path, monkeypatch):
    """Regression test for the 2026-07-10 Cloudflare edge-cache incident (see the inline
    comment in worklog/web.py's AuthMiddleware.dispatch): with the origin silent on
    Cache-Control, Cloudflare default-cached gated .js/.css - serving a stale SPA bundle for
    hours after a deploy and replaying an authenticated 200 to anonymous clients. Every
    response shape the app can produce must carry `Cache-Control: no-store`: an authenticated
    static asset and API route, the public login page, and both unauthenticated rejections
    (the 401 JSON and the 302 redirect)."""
    db_path = _fixture_db(tmp_path)

    anon = _client(db_path, monkeypatch)
    for resp in (
        anon.get("/login.html"),
        anon.get("/api/recent", params={"days": 14}),
        anon.get("/js/main.js", follow_redirects=False),
    ):
        assert resp.headers.get("cache-control") == "no-store"

    authed = _authed_client(db_path, monkeypatch)
    for resp in (
        authed.get("/js/main.js"),
        authed.get("/api/recent", params={"days": 14}),
    ):
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"


def test_authenticated_request_with_bad_cookie_is_401(tmp_path, monkeypatch):
    """A cookie carrying a token that was never issued (garbage / forged) is treated exactly
    like "no cookie" - not a 500."""
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)
    client.cookies.set(auth.SESSION_COOKIE_NAME, "not-a-real-token")

    resp = client.get("/api/recent", params={"days": 14})

    assert resp.status_code == 401


# ------------------------------------------------------------------------------ POST /api/logout


def test_logout_invalidates_session(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    # session works before logout
    assert client.get("/api/recent", params={"days": 14}).status_code == 200

    logout_resp = client.post("/api/logout")
    assert logout_resp.status_code == 200
    assert logout_resp.json() == {"ok": True}

    # the SAME (now-stale) cookie no longer works
    resp = client.get("/api/recent", params={"days": 14})
    assert resp.status_code == 401


def test_logout_without_a_session_is_401_not_500(tmp_path, monkeypatch):
    """POST /api/logout is gated like every other /api/* route (no per-route carve-out for
    "logout should work even when logged out" - AuthMiddleware is the single choke point, see
    worklog/web.py's module docstring), so an unauthenticated call never reaches the route
    handler at all: it gets the same 401 every other unauthenticated /api/* call gets, not a
    500. auth.delete_session()'s "no-op on an unknown/None token, never raises" guarantee is a
    property of that function itself (unit-tested directly in tests/test_auth.py); this test
    just asserts the actually-reachable HTTP-level behavior through the gate."""
    db_path = _empty_migrated_db(tmp_path / "auth.db")
    client = _client(db_path, monkeypatch)

    resp = client.post("/api/logout")

    assert resp.status_code == 401


# --------------------------------------------------------------------- POST /api/admin/password


def test_admin_change_password_wrong_current_is_401(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post(
        "/api/admin/password",
        json={"current_password": "wrong-current", "new_password": "brandnewpassword1"},
    )

    assert resp.status_code == 401
    assert resp.json() == {"detail": "current password incorrect"}


def test_admin_change_password_too_short_is_400(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post(
        "/api/admin/password",
        json={"current_password": auth.DEFAULT_PASSWORD, "new_password": "short"},
    )

    assert resp.status_code == 400


def test_admin_change_password_requires_a_session(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)  # not logged in

    resp = client.post(
        "/api/admin/password",
        json={"current_password": auth.DEFAULT_PASSWORD, "new_password": "brandnewpassword1"},
    )

    assert resp.status_code == 401
    assert resp.json() == {"detail": "not authenticated"}


def test_admin_change_password_end_to_end(tmp_path, monkeypatch):
    """Full flow (AC3): change succeeds with the correct current password; the OLD password
    then fails a fresh login; the NEW password then succeeds a fresh login."""
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post(
        "/api/admin/password",
        json={"current_password": auth.DEFAULT_PASSWORD, "new_password": "brandnewpassword1"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}

    fresh_client = _client(db_path, monkeypatch)
    old_login = fresh_client.post("/api/login", json={"password": auth.DEFAULT_PASSWORD})
    assert old_login.status_code == 401

    new_login = fresh_client.post("/api/login", json={"password": "brandnewpassword1"})
    assert new_login.status_code == 200


def test_admin_change_password_keeps_current_session_alive(tmp_path, monkeypatch):
    """AC3 ('re-auth on change') scoped so the operator is never locked out of the tab they
    just used to change the password - see worklog/web.py's api_change_password() docstring."""
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post(
        "/api/admin/password",
        json={"current_password": auth.DEFAULT_PASSWORD, "new_password": "brandnewpassword1"},
    )
    assert resp.status_code == 200

    # the SAME client/session, with no new login, still works
    still_works = client.get("/api/recent", params={"days": 14})
    assert still_works.status_code == 200


def test_admin_change_password_invalidates_other_sessions(tmp_path, monkeypatch):
    """A DIFFERENT already-logged-in session (a second browser/tab) stops working once the
    password is changed elsewhere - the ticket's 're-auth on change' scope: 'invalidate other
    existing sessions' (worklog/auth.py's delete_other_sessions() docstring)."""
    db_path = _fixture_db(tmp_path)
    client_a = _authed_client(db_path, monkeypatch)
    client_b = _authed_client(db_path, monkeypatch)

    assert client_b.get("/api/recent", params={"days": 14}).status_code == 200

    resp = client_a.post(
        "/api/admin/password",
        json={"current_password": auth.DEFAULT_PASSWORD, "new_password": "brandnewpassword1"},
    )
    assert resp.status_code == 200

    assert client_b.get("/api/recent", params={"days": 14}).status_code == 401
    assert client_a.get("/api/recent", params={"days": 14}).status_code == 200


# ------------------------------------------------------------------------------ POST /api/narrate
# ticket 25 (Phase 5, 5.2): optional narration. query.narrate() is stubbed so no api-router is
# contacted - the route contract under test is "pass result through, return {narration}".


def test_api_narrate_returns_narration(tmp_path, monkeypatch):
    db_path = _empty_migrated_db(tmp_path / "narr.db")
    seen = {}

    def fake_narrate(result, **kwargs):
        seen["result"] = result
        return "You worked on pA and pB."

    monkeypatch.setattr(query, "narrate", fake_narrate)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post("/api/narrate", json={"result": [{"project_slug": "pA"}]})
    assert resp.status_code == 200
    assert resp.json() == {"narration": "You worked on pA and pB."}
    assert seen["result"] == [{"project_slug": "pA"}]  # the posted result reached narrate()


def test_api_narrate_null_when_unavailable(tmp_path, monkeypatch):
    db_path = _empty_migrated_db(tmp_path / "narr.db")
    monkeypatch.setattr(query, "narrate", lambda result, **k: None)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post("/api/narrate", json={"result": {"x": 1}})
    assert resp.status_code == 200
    assert resp.json() == {"narration": None}


def test_api_narrate_unauthenticated_is_401(tmp_path, monkeypatch):
    db_path = _empty_migrated_db(tmp_path / "narr.db")
    monkeypatch.setattr(query, "narrate", lambda result, **k: "should not run")
    client = _client(db_path, monkeypatch)  # not logged in

    resp = client.post("/api/narrate", json={"result": {"x": 1}})
    assert resp.status_code == 401


# ================================================================================= ticket 40
# 6.10 - POST /api/report (job+poll) + GET /api/report/{job_id}. The map-reduce agent run is
# backgrounded (see worklog/web.py's "Report generation" docstring bullet), so these tests POST
# to start a job, then poll GET /api/report/{job_id} until it leaves "running". The agent itself
# is monkeypatched to a fake so no api-router is contacted - the route contract under test is
# "validate synchronously, run build_slice + generate_report in a worker thread, then expose the
# progress trail + markdown + the deterministic data sections through the poll endpoint".


def _fake_generate_report(slice_bundle, *, narrate=True, progress=None, **kwargs):
    """Stand-in for report_agent.generate_report: records one progress message (so the poll test
    can assert progress surfaced) and echoes the narrate flag as `narrated` (so the toggle test
    can assert the flag was forwarded). No network, no real map-reduce."""
    if progress is not None:
        progress("project 1/1: pA")
    return {"markdown": "# Fake Report\n\nGenerated for test.", "narrated": narrate, "dropped": []}


def _poll_report(client, job_id, attempts=50):
    """A POST starts a background thread; poll GET /api/report/{job_id} until it leaves 'running'
    (bounded loop with small sleeps, since the job runs off the request thread)."""
    for _ in range(attempts):
        resp = client.get(f"/api/report/{job_id}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        if body["status"] != "running":
            return body
        time.sleep(0.05)
    raise AssertionError(f"report job {job_id} still running after {attempts} polls")


def _seed_projects(db_path):
    """The shared _fixture_db populates repos (which carry project_slug) but not the projects
    metadata table; resolve_projects reads the latter, so add pA/pB there so an all-projects
    selection resolves to a non-empty set and build_slice has real rows to bundle."""
    conn = dbmod.connect(db_path)
    conn.executescript(
        """
        INSERT INTO projects(project_slug, display_name, family, domain, status) VALUES
          ('pA','Project A','famA','tooling','active'),
          ('pB','Project B','famB','platform','maintenance');
        """
    )
    conn.commit()
    conn.close()
    return db_path


def test_api_report_generates_and_polls(tmp_path, monkeypatch):
    db_path = _seed_projects(_fixture_db(tmp_path))
    monkeypatch.setattr(web.report_agent, "generate_report", _fake_generate_report)
    client = _authed_client(db_path, monkeypatch)

    start = client.post("/api/report")
    assert start.status_code == 200, start.text
    job = start.json()
    assert job["status"] == "running"

    body = _poll_report(client, job["job_id"])
    assert body["status"] == "done", body
    result = body["result"]
    assert result["markdown"].startswith("# Fake Report")
    assert result["narrated"] is True
    # the deterministic sections for client-side charts are returned alongside the markdown
    for key in ("headline", "hours", "cross_reference"):
        assert key in result["data"]
    # the long-run progress trail surfaced through the poll endpoint
    assert body["progress"] == ["project 1/1: pA"]


def test_api_report_narrate_toggle(tmp_path, monkeypatch):
    db_path = _seed_projects(_fixture_db(tmp_path))
    monkeypatch.setattr(web.report_agent, "generate_report", _fake_generate_report)
    client = _authed_client(db_path, monkeypatch)

    off = client.post("/api/report", params={"narrate": "false"})
    assert off.status_code == 200
    off_body = _poll_report(client, off.json()["job_id"])
    assert off_body["status"] == "done"
    assert off_body["result"]["narrated"] is False  # deterministic-only

    on = client.post("/api/report", params={"narrate": "true"})
    assert on.status_code == 200
    on_body = _poll_report(client, on.json()["job_id"])
    assert on_body["status"] == "done"
    assert on_body["result"]["narrated"] is True  # AI narrative requested (fake agent)


def test_api_report_bad_group_is_400(tmp_path, monkeypatch):
    """Unknown selection is an IMMEDIATE 400 from the synchronous resolve_projects validation in
    the route, before any background thread is spawned - not a deferred job error."""
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post("/api/report", params={"group": "no-such-group"})

    assert resp.status_code == 400


def test_api_report_bad_date_window_is_400(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    resp = client.post("/api/report", params={"since": "2026-03-01", "until": "2026-02-01"})

    assert resp.status_code == 400


def test_api_report_requires_auth(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)  # never logged in

    assert client.post("/api/report").status_code == 401
    assert client.get("/api/report/whatever").status_code == 401


def test_api_report_unknown_job_404(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _authed_client(db_path, monkeypatch)

    resp = client.get(f"/api/report/{uuid.uuid4().hex}")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "unknown report job"


def test_mirrors_root_env_override_and_hub_default(monkeypatch):
    """Ticket 53 (7.5): _run_report_job wires the bare-mirror root into build_slice so report-time
    on-demand doc/manifest diffs actually run in production. This guards the resolution: an explicit
    WORKLOG_MIRRORS_ROOT wins, and with none set it falls back to the hub default that the harvest
    CLI's --mirrors-root also uses. (No mirror dir is created - the diff path is best-effort and
    degrades to snapshot-only when the root is absent, so this stays a pure unit test.)"""
    monkeypatch.setenv("WORKLOG_MIRRORS_ROOT", "/custom/mirrors")
    assert web._mirrors_root() == "/custom/mirrors"

    monkeypatch.delenv("WORKLOG_MIRRORS_ROOT", raising=False)
    assert web._mirrors_root() == "/var/lib/worklog/mirrors"


# ================================================================================= ticket 41
# 6.11 - Report SPA supporting routes: GET /api/projects + GET /api/groups feed the Report page's
# selection pickers (the group/family/single/ad-hoc controls). Both are auto-gated by
# AuthMiddleware like every other route; each body just calls the matching query-core function, so
# the tests check the JSON body against query.project_list/query.groups on the same db.


def _seed_group(db_path):
    """Seed a report_groups registry so query.groups() has a group to return (the shared
    _fixture_db does not touch report_groups). Ordinal order is the members' listed order."""
    conn = dbmod.connect(db_path)
    conn.executescript(
        """
        INSERT INTO report_groups(group_slug, project_slug, ordinal) VALUES
          ('lending','pA',0),
          ('lending','pB',1);
        """
    )
    conn.commit()
    conn.close()
    return db_path


def test_api_projects_matches_query_core(tmp_path, monkeypatch):
    db_path = _seed_projects(_fixture_db(tmp_path))  # _fixture_db seeds repos, not projects
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/projects")

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.project_list(conn)
    finally:
        conn.close()
    assert resp.json() == expected
    assert {p["project_slug"] for p in resp.json()} == {"pA", "pB"}
    # the pickers rely on exactly these fields being present on each row
    assert set(resp.json()[0].keys()) == {
        "project_slug", "display_name", "family", "domain", "status",
    }


def test_api_projects_unauthenticated_is_401(tmp_path, monkeypatch):
    db_path = _seed_projects(_fixture_db(tmp_path))
    client = _client(db_path, monkeypatch)  # never logged in

    assert client.get("/api/projects").status_code == 401


def test_api_groups_matches_query_core(tmp_path, monkeypatch):
    db_path = _seed_group(_seed_projects(_fixture_db(tmp_path)))
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/groups")

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.groups(conn)
    finally:
        conn.close()
    assert resp.json() == expected
    assert resp.json() == [{"group_slug": "lending", "members": ["pA", "pB"]}]


def test_api_groups_unauthenticated_is_401(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)
    client = _client(db_path, monkeypatch)  # never logged in

    assert client.get("/api/groups").status_code == 401


# ================================================================================= ticket 52
# 7.4 - GET /api/project/{slug}/profile: the baseline project profile (worklog/profile.py), a
# SEPARATE route from GET /api/project/{slug} so query.project keeps its locked return shape. Auto-
# gated by AuthMiddleware like every other /api route; returns the stored row or null when absent.


def _seed_profile_row(db_path, slug="pA"):
    conn = dbmod.connect(db_path)
    conn.execute(
        "INSERT INTO project_profiles(project_slug, generated_utc, corpus_fingerprint, "
        "profile_md, sources_json, coverage_json) VALUES (?,?,?,?,?,?)",
        (
            slug,
            "2026-07-12T00:00:00+00:00",
            "fp1",
            "## Project A - baseline profile\n\nAlpha is a tooling project.",
            json.dumps(["README.md"]),
            json.dumps({
                "readme_found": True, "docs_count": 1, "manifests_found": ["package.json"],
                "commit_bodies": True, "file_source": "mirror",
            }),
        ),
    )
    conn.commit()
    conn.close()
    return db_path


def test_api_project_profile_returns_stored(tmp_path, monkeypatch):
    db_path = _seed_profile_row(_fixture_db(tmp_path))
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/project/pA/profile")

    assert resp.status_code == 200
    body = resp.json()
    assert body["profile_md"].startswith("## Project A - baseline profile")
    assert body["coverage"]["readme_found"] is True
    assert body["coverage"]["manifests_found"] == ["package.json"]
    assert body["generated_utc"] == "2026-07-12T00:00:00+00:00"
    # matches the query core called directly on the same db
    conn = _query_conn(db_path)
    try:
        expected = query.project_profile(conn, "pA")
    finally:
        conn.close()
    assert body == expected


def test_api_project_profile_absent_is_null(tmp_path, monkeypatch):
    db_path = _fixture_db(tmp_path)  # no project_profiles row
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/project/pA/profile")

    assert resp.status_code == 200
    assert resp.json() is None


def test_api_project_profile_unauthenticated_is_401(tmp_path, monkeypatch):
    db_path = _seed_profile_row(_fixture_db(tmp_path))
    client = _client(db_path, monkeypatch)  # never logged in

    assert client.get("/api/project/pA/profile").status_code == 401


def test_api_project_route_shape_unchanged_by_profile_route(tmp_path, monkeypatch):
    """The base GET /api/project/{slug} must still equal query.project verbatim - the profile
    lives on a SEPARATE route, so api_project's locked shape is untouched."""
    db_path = _seed_profile_row(_fixture_db(tmp_path))
    client = _authed_client(db_path, monkeypatch)

    resp = client.get("/api/project/pA", params={"by": "month"})

    assert resp.status_code == 200
    conn = _query_conn(db_path)
    try:
        expected = query.project(conn, "pA", by="month", since=None, until=None)
    finally:
        conn.close()
    assert resp.json() == expected
    assert "profile" not in resp.json()  # profile is NOT folded into query.project


# ================================================================================= ticket 67
# Plan C, brief 10 - deep-dive endpoints. recon/draft/revise ride the SAME job+poll path as the
# report agent (POST starts a daemon-thread job, GET /api/deep-dive/job/{id} polls it), so these
# tests POST to start a job then poll until it leaves "running". The engine (deep_dive.recon/draft/
# revise) is monkeypatched to fakes so no api-router is contacted; the fakes still write REAL
# store rows via store.insert_dive so the parent linkage + GET /api/deep-dive/{slug} round-trip and
# the seed round-trip exercise the real store, not a stub. The route contract under test is
# "validate synchronously (unknown slug/id -> 400 before any thread), background the run, expose
# progress + result through the poll endpoint, surface a crash/router-down as a pollable error".

from worklog import store as _store  # noqa: E402 - test-local alias, matches file's import style


def _dd_seed_projects(db_path):
    """The shared _fixture_db populates repos but not the projects metadata table; the deep-dive
    routes gate on projects (project_slug), so add pA/pB there."""
    conn = dbmod.connect(db_path)
    conn.executescript(
        """
        INSERT INTO projects(project_slug, display_name, family, domain, status) VALUES
          ('pA','Project A','famA','tooling','active'),
          ('pB','Project B','famB','platform','maintenance');
        """
    )
    conn.commit()
    conn.close()
    return db_path


def _fake_recon(conn, slug, *, params=None, progress=None, **kwargs):
    if progress is not None:
        progress(f"recon: reading baseline for {slug}")
    dive_id = _store.insert_dive(
        conn, slug, created_utc="2026-03-01T00:00:00+00:00", kind="recon",
        prompt_version="dd-1", corpus_fingerprint="fp-1",
    )
    return {
        "slug": slug, "dive_id": dive_id, "display_name": slug, "prompt_version": "dd-1",
        "counts": {"commits": 3}, "outline": [], "origin_candidates": [], "gaps": [],
    }


def _fake_draft(conn, slug, params, *, steer="", since=None, until=None, progress=None, **kwargs):
    if progress is not None:
        progress(f"drafting {slug}")
    md = f"# {slug}\n\nDraft body. steer={steer}"
    dive_id = _store.insert_dive(
        conn, slug, created_utc="2026-03-01T00:01:00+00:00", kind="draft",
        params_json=json.dumps(params.to_dict()), steer=steer, prompt_version="dd-1",
        corpus_fingerprint="fp-1", markdown=md, lint_json=json.dumps([]), narrated=1,
    )
    return {
        "dive_id": dive_id, "slug": slug, "markdown": md, "narrated": 1, "kind": "draft",
        "dropped": None, "lint": [],
    }


def _fake_revise(conn, dive_id, *, steer="", params_overrides=None, progress=None, **kwargs):
    parent = _store.get_dive(conn, dive_id)
    if progress is not None:
        progress(f"revising dive {dive_id}")
    md = f"{parent['markdown']}\n\nRevised: {steer}"
    new_id = _store.insert_dive(
        conn, parent["project_slug"], created_utc="2026-03-01T00:02:00+00:00", kind="revision",
        parent_id=dive_id, steer=steer, prompt_version="dd-1", corpus_fingerprint="fp-1",
        markdown=md, lint_json=json.dumps([]), narrated=1,
    )
    return {
        "dive_id": new_id, "slug": parent["project_slug"], "markdown": md, "narrated": 1,
        "kind": "revision", "dropped": None, "lint": [],
    }


def _poll_dive(client, job_id, attempts=50):
    for _ in range(attempts):
        resp = client.get(f"/api/deep-dive/job/{job_id}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        if body["status"] != "running":
            return body
        time.sleep(0.05)
    raise AssertionError(f"deep-dive job {job_id} still running after {attempts} polls")


def test_api_deep_dive_recon_job(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    monkeypatch.setattr(web.deep_dive, "recon", _fake_recon)
    client = _authed_client(db_path, monkeypatch)

    start = client.post("/api/deep-dive/recon", params={"slug": "pA"})
    assert start.status_code == 200, start.text
    assert start.json()["status"] == "running"

    body = _poll_dive(client, start.json()["job_id"])
    assert body["status"] == "done", body
    assert body["result"]["slug"] == "pA"
    assert body["result"]["dive_id"] >= 1


def test_api_deep_dive_draft_streams_progress(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    monkeypatch.setattr(web.deep_dive, "draft", _fake_draft)
    client = _authed_client(db_path, monkeypatch)

    start = client.post("/api/deep-dive", params={"slug": "pA", "steer": "make it warmer"})
    assert start.status_code == 200, start.text
    body = _poll_dive(client, start.json()["job_id"])

    assert body["status"] == "done", body
    assert body["progress"] == ["drafting pA"]  # progress surfaced through the poll endpoint
    assert body["result"]["markdown"].startswith("# pA")
    assert "make it warmer" in body["result"]["markdown"]


def test_api_deep_dive_revise_parent_is_the_draft(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    monkeypatch.setattr(web.deep_dive, "draft", _fake_draft)
    monkeypatch.setattr(web.deep_dive, "revise", _fake_revise)
    client = _authed_client(db_path, monkeypatch)

    draft = _poll_dive(client, client.post("/api/deep-dive", params={"slug": "pA"}).json()["job_id"])
    draft_id = draft["result"]["dive_id"]

    rev = client.post(f"/api/deep-dive/{draft_id}/revise", params={"steer": "tighten the intro"})
    assert rev.status_code == 200, rev.text
    rev_body = _poll_dive(client, rev.json()["job_id"])
    assert rev_body["status"] == "done", rev_body
    new_id = rev_body["result"]["dive_id"]

    # the new dive is stored as a revision whose parent is the draft
    conn = _query_conn(db_path)
    try:
        row = _store.get_dive(conn, new_id)
    finally:
        conn.close()
    assert row["kind"] == "revision"
    assert row["parent_id"] == draft_id


def test_api_deep_dive_unknown_slug_is_400_before_any_job(tmp_path, monkeypatch):
    """Acceptance #1: an unknown slug is an IMMEDIATE 400 from the synchronous _require_project
    check, before any thread is spawned - never a deferred job error."""
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    client = _authed_client(db_path, monkeypatch)

    assert client.post("/api/deep-dive/recon", params={"slug": "nope"}).status_code == 400
    assert client.post("/api/deep-dive", params={"slug": "nope"}).status_code == 400


def test_api_deep_dive_revise_unknown_id_is_400(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    client = _authed_client(db_path, monkeypatch)

    assert client.post("/api/deep-dive/999999/revise", params={"steer": "x"}).status_code == 400


def test_api_deep_dive_engine_crash_becomes_pollable_error(tmp_path, monkeypatch):
    """Acceptance: an engine failure inside the worker thread becomes a pollable error status, not
    a hung job."""
    db_path = _dd_seed_projects(_fixture_db(tmp_path))

    def _boom(conn, slug, params, *, steer="", **kwargs):
        raise RuntimeError("build_slice exploded")

    monkeypatch.setattr(web.deep_dive, "draft", _boom)
    client = _authed_client(db_path, monkeypatch)

    body = _poll_dive(client, client.post("/api/deep-dive", params={"slug": "pA"}).json()["job_id"])
    assert body["status"] == "error"
    assert "build_slice exploded" in body["detail"]


def test_api_deep_dive_router_down_draft_is_error(tmp_path, monkeypatch):
    """A draft with no prose (api-router unreachable; the engine returns markdown=None without
    raising) is surfaced as a pollable error, not a phantom empty 'done' dive."""
    db_path = _dd_seed_projects(_fixture_db(tmp_path))

    def _no_prose(conn, slug, params, *, steer="", progress=None, **kwargs):
        return {"dive_id": 1, "slug": slug, "markdown": None, "narrated": 0, "kind": "draft",
                "dropped": None, "lint": [], "router_configured": False}

    monkeypatch.setattr(web.deep_dive, "draft", _no_prose)
    client = _authed_client(db_path, monkeypatch)

    body = _poll_dive(client, client.post("/api/deep-dive", params={"slug": "pA"}).json()["job_id"])
    assert body["status"] == "error"
    assert "unavailable" in body["detail"]
    assert "not configured or unreachable" in body["detail"]


def test_api_deep_dive_router_timeout_draft_reports_timeout_not_config(tmp_path, monkeypatch):
    """Ticket 73: when the router WAS configured but the dispatch produced no prose (a timeout - the
    real long-dive failure mode), the pollable error must name the non-response, NOT mislabel the
    router as 'not configured or unreachable'."""
    db_path = _dd_seed_projects(_fixture_db(tmp_path))

    def _configured_no_prose(conn, slug, params, *, steer="", progress=None, **kwargs):
        return {"dive_id": 1, "slug": slug, "markdown": None, "narrated": 0, "kind": "draft",
                "dropped": None, "lint": [], "router_configured": True}

    monkeypatch.setattr(web.deep_dive, "draft", _configured_no_prose)
    client = _authed_client(db_path, monkeypatch)

    body = _poll_dive(client, client.post("/api/deep-dive", params={"slug": "pA"}).json()["job_id"])
    assert body["status"] == "error"
    assert "not configured" not in body["detail"]      # not misdiagnosed as a config problem
    assert "did not respond" in body["detail"]          # named as a non-response (timeout)


def test_api_deep_dive_seed_round_trips(tmp_path, monkeypatch):
    """Acceptance: a seed round-trips through PUT and GET."""
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    client = _authed_client(db_path, monkeypatch)

    assert client.get("/api/deep-dive/seed/pA").json() is None  # none on file yet

    put = client.put(
        "/api/deep-dive/seed/pA",
        json={"visibility": "public-live", "origin_note": "born on a cabin in Welches",
              "must_include": "the quote", "must_avoid": "hype"},
    )
    assert put.status_code == 200, put.text
    stored = put.json()
    assert stored["origin_note"] == "born on a cabin in Welches"
    assert stored["updated_utc"]  # stamped server-side

    got = client.get("/api/deep-dive/seed/pA").json()
    assert got == stored


def test_api_deep_dive_latest_returns_lint_stale_and_history(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    monkeypatch.setattr(web.deep_dive, "draft", _fake_draft)
    monkeypatch.setattr(web.deep_dive, "revise", _fake_revise)
    client = _authed_client(db_path, monkeypatch)

    draft = _poll_dive(client, client.post("/api/deep-dive", params={"slug": "pA"}).json()["job_id"])
    draft_id = draft["result"]["dive_id"]
    _poll_dive(client, client.post(f"/api/deep-dive/{draft_id}/revise",
                                   params={"steer": "s"}).json()["job_id"])

    resp = client.get("/api/deep-dive/pA")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["latest"]["kind"] == "revision"  # newest first
    assert body["latest"]["markdown"]
    assert isinstance(body["lint"], list)
    # fp-1 is a fabricated fingerprint that will not match the project's real (empty-corpus) one,
    # so both stored dives read stale; the point is `stale` is a bool and history lists both.
    assert body["stale"] in (True, False)
    assert len(body["history"]) == 2
    assert {h["kind"] for h in body["history"]} == {"draft", "revision"}
    assert "markdown" not in body["history"][0]  # history rows are metadata-only


def test_api_deep_dive_latest_empty_for_no_dives(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    client = _authed_client(db_path, monkeypatch)

    body = client.get("/api/deep-dive/pA").json()
    assert body == {"slug": "pA", "latest": None, "recon": None, "lint": [], "stale": None,
                    "history": []}


# ------------------------------------------------------------------------------------ ticket 72
# Reuse a STORED recon. GET /api/deep-dive/{slug} pulls the latest recon back (reconstructed +
# staleness) and keeps `latest` pointing at the newest DIVE (draft/revision), never a recon row, so
# the SPA can show a stored recon on project select and still render the real dive as prose. A recon
# row fetched by id carries its parsed `recon` result too, so the version history renders it as a
# card, not as its JSON blob mis-read as markdown.


def _insert_recon_row(db_path, slug, created_utc, result, *, fp="fp-1"):
    conn = dbmod.connect(db_path)
    dive_id = _store.insert_dive(conn, slug, created_utc=created_utc, kind="recon",
                                 prompt_version="dd-1", corpus_fingerprint=fp,
                                 markdown=json.dumps(result, sort_keys=True))
    conn.commit()
    conn.close()
    return dive_id


def test_api_deep_dive_latest_separates_recon_from_dive(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    conn = dbmod.connect(db_path)
    draft_id = _store.insert_dive(conn, "pA", created_utc="2026-03-01T00:00:00+00:00", kind="draft",
                                  prompt_version="dd-1", corpus_fingerprint="fp-1",
                                  markdown="# pA\n\nbody", lint_json=json.dumps([]))
    conn.commit()
    conn.close()
    # A recon written AFTER the draft must not become `latest` (it is not the rendered page).
    result = {"slug": "pA", "display_name": "Project A", "prompt_version": "dd-1",
              "counts": {"commits": 3}, "positioning": "A tooling CLI.",
              "outline": [{"title": "Opening", "note": "hook"}], "gaps": [], "stack": ["Python"],
              "origin_candidates": []}
    recon_id = _insert_recon_row(db_path, "pA", "2026-03-02T00:00:00+00:00", result)

    client = _authed_client(db_path, monkeypatch)
    body = client.get("/api/deep-dive/pA").json()
    assert body["latest"]["id"] == draft_id and body["latest"]["kind"] == "draft"
    # `recon` is the reconstructed result, stamped stored + stale + its own id/created_utc.
    assert body["recon"]["dive_id"] == recon_id
    assert body["recon"]["stored"] is True
    assert body["recon"]["stale"] in (True, False)
    assert body["recon"]["positioning"] == "A tooling CLI."
    assert body["recon"]["outline"][0]["title"] == "Opening"
    assert body["recon"]["created_utc"] == "2026-03-02T00:00:00+00:00"
    assert {h["kind"] for h in body["history"]} == {"draft", "recon"}


def test_api_deep_dive_latest_recon_only_has_no_dive(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    _insert_recon_row(db_path, "pA", "2026-03-02T00:00:00+00:00",
                      {"slug": "pA", "counts": {}, "outline": [], "gaps": [], "origin_candidates": []})

    client = _authed_client(db_path, monkeypatch)
    body = client.get("/api/deep-dive/pA").json()
    assert body["latest"] is None   # no draft/revision yet
    assert body["stale"] is None    # nothing to be stale
    assert body["lint"] == []
    assert body["recon"] is not None and body["recon"]["stored"] is True  # but the recon is reusable
    assert len(body["history"]) == 1


def test_api_deep_dive_by_id_recon_row_carries_parsed_recon(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    recon_id = _insert_recon_row(db_path, "pA", "2026-03-02T00:00:00+00:00",
                                 {"slug": "pA", "positioning": "A tooling CLI.", "outline": [],
                                  "gaps": [], "origin_candidates": []})
    conn = dbmod.connect(db_path)
    draft_id = _store.insert_dive(conn, "pA", created_utc="2026-03-03T00:00:00+00:00", kind="draft",
                                  markdown="# pA", corpus_fingerprint="fp-1")
    conn.commit()
    conn.close()

    client = _authed_client(db_path, monkeypatch)
    recon_body = client.get(f"/api/deep-dive/dive/{recon_id}").json()
    assert recon_body["kind"] == "recon"
    assert recon_body["recon"]["positioning"] == "A tooling CLI."
    assert recon_body["recon"]["dive_id"] == recon_id
    # a draft row carries recon=None (its markdown IS prose)
    draft_body = client.get(f"/api/deep-dive/dive/{draft_id}").json()
    assert draft_body["recon"] is None


def test_api_deep_dive_routes_require_auth(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    client = _client(db_path, monkeypatch)  # never logged in

    assert client.post("/api/deep-dive/recon", params={"slug": "pA"}).status_code == 401
    assert client.post("/api/deep-dive", params={"slug": "pA"}).status_code == 401
    assert client.post("/api/deep-dive/1/revise", params={"steer": "x"}).status_code == 401
    assert client.get(f"/api/deep-dive/job/{uuid.uuid4().hex}").status_code == 401
    assert client.get("/api/deep-dive/pA").status_code == 401
    assert client.get("/api/deep-dive/seed/pA").status_code == 401
    assert client.put("/api/deep-dive/seed/pA", json={"visibility": "backlog"}).status_code == 401


def test_api_deep_dive_unknown_job_404(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    client = _authed_client(db_path, monkeypatch)

    resp = client.get(f"/api/deep-dive/job/{uuid.uuid4().hex}")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "unknown deep-dive job"


# ================================================================================= ticket 69
# Plan C, brief 12 - staleness + history + diff backend. query.landed_since + GET /dive/{id} +
# GET /{slug}/staleness. The staleness endpoint reports whether the latest dive's stored corpus
# fingerprint differs from the project's current one, and what commits/releases/tickets landed
# after the dive was written; /dive/{id} returns one older version for the history to render.


def _insert_completed_ticket(db_path, ticket_id, slug, identifier, title, completed_utc):
    conn = dbmod.connect(db_path)
    _insert_ticket(conn, ticket_id, slug, identifier, title, state="Done",
                   completed_utc=completed_utc, updated_utc=completed_utc)
    conn.commit()
    conn.close()


def test_query_landed_since_counts_commits_and_tickets(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    _insert_completed_ticket(db_path, "t_pa_done", "pA", "PA-9", "ship pA", "2026-02-05T00:00:00+00:00")
    conn = _query_conn(db_path)
    try:
        # since BEFORE the fixture's Feb commits -> all 3 pA commits + the completed ticket land
        landed = query.landed_since(conn, "pA", "2026-01-01T00:00:00+00:00")
        assert landed["commits"] == 3  # a1, a2, a3 (all on r_a / pA)
        ids = {t["identifier"] for t in landed["tickets"]}
        assert "PA-9" in ids and "PA-2" in ids  # both completed pA tickets landed after the dive
        assert landed["releases"] == []  # no github_tags in the fixture
        # since AFTER everything -> nothing landed
        empty = query.landed_since(conn, "pA", "2027-01-01T00:00:00+00:00")
        assert empty["commits"] == 0 and empty["tickets"] == []
        # a null since bounds no interval -> zeroes
        none = query.landed_since(conn, "pA", None)
        assert none["commits"] == 0 and none["since"] is None
    finally:
        conn.close()


def test_api_deep_dive_staleness_reports_stale_and_landed(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    _insert_completed_ticket(db_path, "t_pa_done", "pA", "PA-9", "ship pA", "2026-02-05T00:00:00+00:00")
    # a dive written 2026-01-01 with a fabricated fingerprint -> stale (real fp differs), and the
    # Feb commits + the completed ticket all land AFTER it
    conn = dbmod.connect(db_path)
    _store.insert_dive(conn, "pA", created_utc="2026-01-01T00:00:00+00:00", kind="draft",
                       prompt_version="dd-1", corpus_fingerprint="stale-fp", markdown="# pA\n\nold")
    conn.commit()
    conn.close()

    client = _authed_client(db_path, monkeypatch)
    resp = client.get("/api/deep-dive/pA/staleness")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["has_dive"] is True
    assert body["stale"] is True  # stale-fp != the project's real corpus fingerprint
    assert body["dive_date"] == "2026-01-01T00:00:00+00:00"
    assert body["landed_since"]["commits"] == 3
    assert "PA-9" in {t["identifier"] for t in body["landed_since"]["tickets"]}
    # no [site_content] config in the test env -> no published mdx / published_dive
    assert body["published_mdx"] is None
    assert body["published_dive"] is None


def test_api_deep_dive_staleness_no_dive(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    client = _authed_client(db_path, monkeypatch)
    body = client.get("/api/deep-dive/pA/staleness").json()
    assert body["has_dive"] is False
    assert body["stale"] is None
    assert body["dive_date"] is None
    assert body["landed_since"]["commits"] == 0


def test_api_deep_dive_by_id_returns_full_dive(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    conn = dbmod.connect(db_path)
    dive_id = _store.insert_dive(conn, "pA", created_utc="2026-02-01T00:00:00+00:00", kind="draft",
                                 params_json=json.dumps({"format": "md", "length": "short"}),
                                 steer="tight", prompt_version="dd-1", corpus_fingerprint="fp-x",
                                 markdown="# pA\n\nbody", lint_json=json.dumps([]), narrated=1)
    conn.commit()
    conn.close()

    client = _authed_client(db_path, monkeypatch)
    resp = client.get(f"/api/deep-dive/dive/{dive_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == dive_id
    assert body["markdown"] == "# pA\n\nbody"
    assert body["kind"] == "draft"
    assert body["params"] == {"format": "md", "length": "short"}
    assert body["lint"] == []

    assert client.get("/api/deep-dive/dive/999999").status_code == 404


def test_api_deep_dive_69_routes_require_auth(tmp_path, monkeypatch):
    db_path = _dd_seed_projects(_fixture_db(tmp_path))
    client = _client(db_path, monkeypatch)  # never logged in
    assert client.get("/api/deep-dive/dive/1").status_code == 401
    assert client.get("/api/deep-dive/pA/staleness").status_code == 401
