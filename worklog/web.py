"""worklog web API (ticket 20, Phase 4.1): FastAPI front end over worklog.query's shared core.

Mirrors worklog/cli.py's role but for HTTP instead of argv: every route below does parameter
parsing + JSON serialization ONLY - the query logic itself lives exactly once, in
worklog.query, imported and called directly (same contract cli.py documents for itself). A
route returns whatever worklog.query returns (list[dict] or dict) and lets FastAPI's default
JSON encoding handle the rest; no response_model reshaping, no second copy of the Section 7
field lists.

Endpoints (docs/WORKFLOW.md Section 7's "Web endpoints mirror these" line):
  GET  /api/recent?days=&author=
  GET  /api/project/{slug}?by=&since=&until=
  GET  /api/simultaneous?by=&since=&until=
  GET  /api/hours?by=&project=
  GET  /api/timeline?since=&until=
  GET  /api/search?q=
  POST /api/harvest?full=&sources=&machines=
  POST /api/report?since=&until=&group=&projects=&family=&narrate=  (starts a job)
  GET  /api/report/{job_id}                                          (polls that job)
  POST /api/deep-dive/recon?slug=&<knobs>                            (starts a recon job)
  POST /api/deep-dive?slug=&steer=&<knobs>&since=&until=             (starts a draft job)
  POST /api/deep-dive/{dive_id}/revise?steer=&<knobs>                (starts a revise job)
  GET  /api/deep-dive/job/{job_id}                                   (polls a deep-dive job)
  GET  /api/deep-dive/{slug}                                         (latest dive + lint + history)
  GET  /api/deep-dive/dive/{dive_id}                                 (one dive by id, for history)
  GET  /api/deep-dive/{slug}/staleness                              (staleness + landed-since + mdx)
  GET  /api/deep-dive/seed/{slug}  /  PUT /api/deep-dive/seed/{slug} (read/write the origin seed)

Judgment calls (documented once here, not repeated per route):

- **DB path.** Every existing entrypoint in this package takes a `db_path` positional/flag
  (see cli.py's DEFAULT_DB docstring) sourced from argv - but `uvicorn worklog.web:app` imports
  this module and talks to the module-level `app` object directly, so there is no argv for a
  `--db` flag to live on. Instead `_db_path()` reads a `WORKLOG_DB` env var, falling back to the
  SAME default filename cli.py uses ("worklog.db"). The hub sets `WORKLOG_DB` in its systemd
  unit (Phase 5); local/dev use can instead run `python -m worklog.web --db PATH`, which is a
  thin wrapper (see `main()` below) that sets the env var itself before calling uvicorn.run(),
  following this package's existing `python -m worklog.<module>` convention (cli.py, oracle.py,
  init_db.py, the four harvesters).
- **Per-request connection.** `get_conn()` opens a fresh `dbmod.connect()` per request and
  closes it after - the same open-then-close-per-invocation pattern every cli.py cmd_* function
  already uses, just scoped to a request instead of a CLI invocation, rather than holding one
  long-lived connection shared across concurrent requests (sqlite3 connections are not
  thread-safe to share, and this is a low-traffic single-operator tool where per-request connect
  overhead is a non-issue).
- **ValueError -> 400.** query.py's project()/simultaneous()/hours() raise plain ValueError for
  an invalid `by` bucket unit; harvest's source resolution (reused from cli.py, see below) raises
  ValueError for an unrecognized `--sources` token. A single `@app.exception_handler(ValueError)`
  converts any of these into a 400 with the exception message as `detail`, rather than each route
  duplicating its own try/except - FastAPI/Starlette dispatches the handler regardless of where in
  the request the ValueError was raised (route body or a called helper).
- **Harvest params via query string, not a JSON body.** POST /api/harvest accepts the same three
  params the CLI's `harvest` subcommand takes (`--full`, `--sources`, `--machines`) as query
  params with the same comma-list-string shape `_resolve_sources`/`_build_harvest_argv` already
  expect, rather than a pydantic JSON-body model - it is a trigger action with no natural request
  payload, and this way `curl -X POST '/api/harvest?sources=git,plane'` needs no body at all,
  keeping this endpoint symmetric with every GET endpoint's query-param style. This also means no
  local pydantic model is defined in this module - FastAPI/pydantic remains a transitive
  dependency of fastapi itself, never imported directly here.
- **Harvest dispatch is reused, not re-derived.** `_run_harvest()` below calls cli.py's own
  `_resolve_sources` / `_build_harvest_argv` / `_SOURCE_MODULES` (the exact functions
  `cmd_harvest` in cli.py uses) instead of re-implementing the "git" -> [git_mirror, git_ssh]
  alias expansion or the per-harvester argv-building (e.g. git_ssh never gets `--full`) a second
  time - see cli.py's own docstrings for why those rules exist.
- **Synchronous, not backgrounded.** A harvest run blocks the POST /api/harvest request until
  every requested source's `main(argv)` returns, then reports each source's exit code. This is
  the simplest option and acceptable for a low-traffic internal tool operated by one person (the
  ticket body explicitly allows either choice and asks to keep it simple) - no job queue, no
  polling-for-status endpoint, no background task bookkeeping to get right. Route handlers here
  are plain `def` (not `async def`), so FastAPI runs each one in a worker thread automatically;
  a slow harvest blocks only its own request/thread, not the whole ASGI event loop, so other
  query endpoints keep responding while a harvest is in flight.
- **Report generation (6.10): job+poll, NOT synchronous.** Unlike POST /api/harvest above,
  POST /api/report does NOT block the request for the whole run: the report agent's map-reduce
  makes MANY api-router calls (one MAP dispatch per project + one REDUCE), so a portfolio-wide
  narrated run can take minutes - long enough that a single blocking request would time out at a
  proxy/browser and give the operator no visibility while it runs. So this endpoint departs from
  the synchronous-harvest stance: it VALIDATES the selection synchronously (resolve_projects +
  the since>until window check, so bad input is still an immediate 400 via the ValueError handler
  above, never a deferred job error), then spawns a daemon `threading.Thread` running
  `_run_report_job`, stores the job under a uuid in the module-level `_REPORT_JOBS` dict, and
  returns `{job_id, status:"running"}` at once; the client polls GET /api/report/{job_id} for
  `progress`/`result`/`detail`. The worker thread opens its OWN db connection (the request's
  get_conn connection is closed at request end, so the thread must not touch it) and its whole
  build_slice/agent body is wrapped in try/except so a crash becomes a pollable
  `status:"error"`+`detail`, not a silent hang. `_REPORT_JOBS` is a plain in-process dict, which
  is fine here because the hub runs a SINGLE uvicorn worker (systemd unit, Phase 5) - there is no
  second process that would need to see the job; a multi-worker deployment would need a shared
  store instead, called out here rather than built. The `progress` list is fed by the optional
  `progress` callback report_agent.generate_report grows for exactly this (a no-op when unused).
- **Static mount ordering.** The static-file mount (ticket 21, Phase 4.2, added below) that
  serves the build-free vanilla-JS SPA living in worklog/static/ is a single additive
  `app.mount(...)` call at the bottom of this module, after every /api/* route is registered
  above it. Starlette's router matches routes in registration order, so the exact-path /api/*
  routes are always checked before the catch-all "/" mount even though the mount's prefix ("/")
  is technically a prefix of every path; nothing about the routes above changed to accommodate
  this. The SPA itself does its own client-side hash routing (#/dashboard, #/project/<slug>,
  ...), so no server-side SPA-fallback route is needed here - StaticFiles(html=True) serving
  index.html at "/" is sufficient.
- **Auth (ticket 27, Phase 4.4).** The web UI is published to the internet via a Cloudflare
  Tunnel (worklog.example.com), so every route in this module - the static SPA mount
  AND every /api/* route, including POST /api/harvest and the read-only GET query routes above
  - sits behind a single choke point: `AuthMiddleware` below, a `BaseHTTPMiddleware` that runs
  in front of Starlette's router entirely (so it gates the mounted StaticFiles app too, not
  just FastAPI's own routes). See `worklog/auth.py` for the password-hashing/session-storage
  design; the judgment calls specific to THIS module:
    - **Public allowlist** is exactly two paths: `/login.html` (a standalone, self-contained
      static page - its own inline CSS/JS, no dependency on the gated SPA bundle) and
      `POST /api/login`. Nothing else is reachable without a valid session cookie, including
      `/docs`, `/redoc`, `/openapi.json` (FastAPI's interactive docs) - gated for consistency
      with "no anonymous access over the tunnel": those pages enumerate the entire API surface,
      which is exactly the kind of thing that should not be handed to an anonymous internet
      client. This is the "safer/more consistent" option the ticket flagged as a judgment call.
    - **401 vs redirect** is decided by path prefix, not by inspecting Accept/X-Requested-With
      headers: an unauthenticated `/api/*` request gets a 401 JSON body (`{"detail": ...}`, the
      same shape the ValueError handler above already uses, so api.js's existing ApiError
      parsing needs no new branch) - never a redirect, since that would silently hand an
      XHR/fetch caller an HTML login page instead of the clean "you're not logged in" signal it
      needs. Every other unauthenticated request (the SPA shell, its JS/CSS, and - per the
      bullet above - /docs et al.) gets a 302 redirect to `/login.html`. This also means a
      direct unauthenticated browser visit to `/docs` redirects to the SPA's login page rather
      than 401ing with a browser-native error dialog - consistent, if you then have to navigate
      back to /docs by hand after logging in; treating /docs as "just another gated page" was
      judged simpler than adding a third response shape for one rarely-hit path.
    - **Cookie flags**: HttpOnly always; SameSite=Lax (see the CSRF bullet just below for why
      this is the chosen mitigation); Secure is set dynamically from
      `request.url.scheme == "https"` at cookie-set time rather than hardcoded True, so the
      cookie still round-trips over the plain-http dev/test boot (`python -m worklog.web`,
      tests/test_web.py's TestClient, and this ticket's own curl live-verification steps all
      talk plain http to 127.0.0.1) while still being marked Secure once deployed behind the
      Cloudflare Tunnel - PROVIDED the hub's production uvicorn invocation is started with
      `--proxy-headers` so Starlette's `request.url.scheme` reflects the
      `X-Forwarded-Proto: https` header cloudflared/the tunnel edge sets (a one-line deploy-
      time flag, called out here rather than implemented, since actually running the tunnel is
      ticket 22's not-yet-executed scope, not this ticket's).
    - **CSRF is deliberately NOT implemented as a separate token scheme.** This app is
      same-origin only (the SPA is served by the exact FastAPI process it calls; there is no
      third-party site that would ever legitimately submit a cross-site form/fetch to it) and
      has exactly one operator. `SameSite=Lax` on the session cookie already blocks the
      classic cross-site-POST-forgery case (a malicious page on another origin cannot get the
      browser to attach the cookie to a state-changing POST here), which is judged sufficient
      for this single-operator internal tool's threat model - a full CSRF-token scheme (double-
      submit cookie, per-form token, etc.) would add real complexity for a marginal gain over
      what SameSite=Lax already provides here. Flagged explicitly as a judgment call for
      reviewer sign-off, per the ticket's own guidance not to over-engineer this.
    - **ensure_default_admin() on every gated request.** AuthMiddleware calls it before
      checking the session (cheap - one `SELECT 1 ... LIMIT`-shaped single-row lookup, see
      worklog/auth.py) so a freshly-migrated worklog.db is immediately usable with the
      documented default password with no separate seed step to remember to run - belt-and-
      suspenders idempotent seeding, consistent with this schema's existing `IF NOT EXISTS`
      idempotency ethos (worklog/migrations/0001_initial.sql's comment).
    - **Login rate limiting.** `api_login` below locks out a caller IP for a while after
      repeated wrong-password attempts (`auth.is_login_locked_out` / `record_login_failure` /
      `clear_login_failures`) - see worklog/auth.py's module docstring for the full judgment
      call. Called out here too because it is the one place this module's auth handling does
      more than "check a cookie": the documented default password plus internet exposure make
      an unthrottled login endpoint a real brute-force target, not just a theoretical one.
    - **Cache-Control: no-store on every response (bugfix, 2026-07-10).** AuthMiddleware stamps
      `Cache-Control: no-store` on everything it returns, because Cloudflare's default
      extension-based caching both served a stale pre-deploy SPA bundle for hours after a code
      deploy AND replayed an authenticated 200 for a gated .js asset to anonymous clients
      (an edge-cache bypass of the login gate). Full incident writeup in the inline comment in
      `AuthMiddleware.dispatch` below.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from . import auth
from . import cli
from . import config as configmod
from . import db as dbmod
from . import deep_dive
from . import harvest_run
from . import profile
from . import query
from . import report
from . import report_agent
from . import store

DEFAULT_DB = "worklog.db"
STATIC_DIR = Path(__file__).resolve().parent / "static"

@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Validate and snapshot tier settings before accepting requests or starting jobs.
    settings = configmod.configure_ai()
    app.state.ai_settings = settings
    yield


app = FastAPI(
    title="Throughline Worklog API",
    description="Query surface over worklog.db (docs/WORKFLOW.md Section 7).",
    lifespan=_lifespan,
)


# --------------------------------------------------------------------------- db connection


def _db_path() -> str:
    """Resolve the worklog SQLite db path for this process. See module docstring."""
    return os.environ.get("WORKLOG_DB", DEFAULT_DB)


def get_conn():
    """FastAPI dependency: one connection per request, closed when the request is done.

    `check_same_thread=False`: a sync-def route's dependency setup, route body, and
    dependency teardown are each dispatched by FastAPI/anyio as separate `run_in_threadpool`
    calls, not guaranteed to land on the same worker thread - see worklog/db.py's connect()
    docstring for the concurrent-request smoke test (ticket 21) that surfaced this as a real
    intermittent 500 (sqlite3.ProgrammingError on conn.close()), not a hypothetical.
    """
    conn = dbmod.connect(_db_path(), check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


# ----------------------------------------------------------------------------- error mapping


@app.exception_handler(ValueError)
def _value_error_handler(request, exc: ValueError) -> JSONResponse:
    """Map worklog.query's (and _run_harvest's) plain ValueErrors to 400, not an unhandled 500."""
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# ------------------------------------------------------------------------------------- auth
# ticket 27 (Phase 4.4): login gate + admin password-change. See the module docstring's "Auth"
# bullet for the judgment calls (public allowlist, 401-vs-redirect, cookie flags, why /docs is
# gated, why ensure_default_admin() runs on every request) and worklog/auth.py's module
# docstring for the hashing/session-storage design itself.

_PUBLIC_PATHS = {"/login.html", "/api/login"}


class AuthMiddleware(BaseHTTPMiddleware):
    """The single choke point every request passes through before Starlette's router sees it -
    this is what actually gates the mounted StaticFiles app (`/`, `/css/*`, `/js/*`) as well as
    every FastAPI route, since BaseHTTPMiddleware wraps the whole ASGI app, not just the
    router. `/login.html` and `POST /api/login` are the only two paths let through
    unconditionally; everything else needs a valid `worklog_session` cookie.

    Every response leaving here - gated or public, 200 or 302/401 - is also stamped
    `Cache-Control: no-store` (see dispatch below for the incident that forced this)."""

    async def dispatch(self, request: Request, call_next):
        response = await self._gate(request, call_next)
        # No shared/CDN cache may hold ANY response from this app. StaticFiles sends no
        # Cache-Control, and Cloudflare default-caches .js/.css by extension (~4h edge TTL)
        # when the origin is silent - which bit twice on 2026-07-10: (a) a code deploy kept
        # serving the pre-deploy SPA bundle for hours (a browser hard refresh cannot evict an
        # edge cache), and (b) the edge cached an *authenticated* 200 for /js/main.js and
        # replayed it to anonymous clients, silently bypassing the login gate this middleware
        # exists to enforce. `no-store` (not `private`/`no-cache`) because the whole SPA is a
        # few KB served to a single operator - a blanket "never cache" is worth more here than
        # any revalidation efficiency. setdefault so a route could still opt into caching
        # explicitly if one ever needs to.
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    async def _gate(self, request: Request, call_next):
        path = request.url.path
        if path in _PUBLIC_PATHS:
            return await call_next(request)

        conn = dbmod.connect(_db_path(), check_same_thread=False)
        try:
            auth.ensure_default_admin(conn)
            token = request.cookies.get(auth.SESSION_COOKIE_NAME)
            authenticated = auth.validate_session(conn, token)
        finally:
            conn.close()

        if authenticated:
            return await call_next(request)

        if path.startswith("/api/"):
            return JSONResponse(status_code=401, content={"detail": "not authenticated"})
        return RedirectResponse(url="/login.html", status_code=302)


app.add_middleware(AuthMiddleware)


class LoginRequest(BaseModel):
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    """See the module docstring's "Cookie flags" bullet for why `secure` is derived from the
    live request's scheme instead of hardcoded True."""
    response.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=token,
        max_age=int(auth.SESSION_TTL.total_seconds()),
        path="/",
        httponly=True,
        secure=(request.url.scheme == "https"),
        samesite="lax",
    )


@app.post("/api/login")
def api_login(
    body: LoginRequest,
    request: Request,
    response: Response,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Verify the single admin password and start a session. Returns a generic 401 on a wrong
    password rather than any detail about the stored hash/salt - there is only one account, so
    this is not about username enumeration, it is about never echoing hash material back to a
    client. See the module docstring's "Auth" bullet for the CSRF-scope judgment call, and its
    "Login rate limiting" bullet for the 429 path below."""
    client_key = request.client.host if request.client else "unknown"
    if auth.is_login_locked_out(client_key):
        raise HTTPException(
            status_code=429,
            detail="too many failed login attempts, try again later",
        )
    auth.ensure_default_admin(conn)
    stored = auth.get_password_hash(conn)
    if not stored or not auth.verify_password(body.password, stored):
        auth.record_login_failure(client_key)
        raise HTTPException(status_code=401, detail="invalid password")
    auth.clear_login_failures(client_key)
    token = auth.create_session(conn)
    _set_session_cookie(response, request, token)
    return {"ok": True}


@app.post("/api/logout")
def api_logout(
    request: Request, response: Response, conn: sqlite3.Connection = Depends(get_conn)
):
    """Delete the session row and clear the cookie. A no-op (not an error) with no/an already-
    invalid cookie - see auth.delete_session()'s docstring."""
    token = request.cookies.get(auth.SESSION_COOKIE_NAME)
    auth.delete_session(conn, token)
    response.delete_cookie(auth.SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@app.post("/api/admin/password")
def api_change_password(
    body: ChangePasswordRequest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Change the single admin password. Requires the CURRENT password even though the caller
    already holds a valid session cookie (AuthMiddleware already gated this route) - the
    acceptance criterion asks for "re-auth on change" as an extra assurance beyond "has a live
    session" (e.g. a hijacked-but-unlocked browser tab should not be able to silently take over
    the account by changing the password with no further proof). On success, every OTHER
    session is invalidated (auth.delete_other_sessions) but the CURRENT one is deliberately
    kept alive, so the operator is never locked out of the tab they just used to change the
    password - see auth.py's delete_other_sessions() docstring for the full judgment-call
    writeup on scoping "re-auth on change" this way rather than nuking every session including
    this one."""
    stored = auth.get_password_hash(conn)
    if not stored or not auth.verify_password(body.current_password, stored):
        raise HTTPException(status_code=401, detail="current password incorrect")
    if len(body.new_password) < 8:
        raise HTTPException(
            status_code=400, detail="new password must be at least 8 characters"
        )
    auth.set_password_hash(conn, auth.hash_password(body.new_password))
    current_token = request.cookies.get(auth.SESSION_COOKIE_NAME)
    auth.delete_other_sessions(conn, keep_token=current_token)
    return {"ok": True}


# --------------------------------------------------------------------------------- query routes


@app.get("/api/recent")
def api_recent(days: int = 14, author: str = "dan", conn: sqlite3.Connection = Depends(get_conn)):
    return query.recent(conn, days=days, author=author)


@app.get("/api/project/{slug}")
def api_project(
    slug: str,
    by: str = "week",
    since: str | None = None,
    until: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return query.project(conn, slug, by=by, since=since, until=until)


@app.get("/api/project/{slug}/profile")
def api_project_profile(slug: str, conn: sqlite3.Connection = Depends(get_conn)):
    """The project's baseline profile (ticket 52, 7.4): {profile_md, coverage, generated_utc} or
    null when none has been generated yet. A SEPARATE route from api_project above so query.project
    keeps its locked return shape (a test asserts api_project's body == query.project verbatim).
    Auto-gated by AuthMiddleware like every other /api route. The Spotlight page renders profile_md
    plus a short 'what was unavailable' line from coverage."""
    return query.project_profile(conn, slug)


@app.get("/api/simultaneous")
def api_simultaneous(
    by: str = "week",
    since: str | None = None,
    until: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return query.simultaneous(conn, by=by, since=since, until=until)


@app.get("/api/hours")
def api_hours(
    by: str = "month", project: str | None = None, conn: sqlite3.Connection = Depends(get_conn)
):
    return query.hours(conn, by=by, project=project)


@app.get("/api/timeline")
def api_timeline(
    since: str | None = None,
    until: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    return query.timeline(conn, since=since, until=until)


@app.get("/api/search")
def api_search(q: str, conn: sqlite3.Connection = Depends(get_conn)):
    return query.search(conn, q)


# ticket 41 (Phase 6, 6.11): thin listing routes the Report SPA page's pickers need - the
# group/family/project lists no other endpoint exposes. Auto-gated by AuthMiddleware like every
# route above; plain one-line `def`s mirroring the query routes.


@app.get("/api/groups")
def api_groups(conn: sqlite3.Connection = Depends(get_conn)):
    return query.groups(conn)


@app.get("/api/projects")
def api_projects(conn: sqlite3.Connection = Depends(get_conn)):
    return query.project_list(conn)


# ------------------------------------------------------------------------------- harvest route


def _run_harvest(
    db_path: str, full: bool, sources_arg: str | None, machines_arg: str | None
) -> dict:
    """Dispatch a harvest run - the web-route body of POST /api/harvest, factored out so the
    route function itself stays a thin params-in/dict-out wrapper. Reuses cli.py's
    `_resolve_sources` (source-alias expansion, raises ValueError on an unknown token) and
    `_build_harvest_argv` (per-harvester argv shape, e.g. git_ssh never gets --full) exactly as
    `cmd_harvest` does - see cli.py's docstrings for why those rules exist. Only the trivial
    comma-split of `machines_arg` is repeated here (cli.py's cmd_harvest does the same one-liner)
    since `_resolve_sources`/`_build_harvest_argv` take an already-split machines list, not a raw
    string, and a single list-comprehension line is not worth extracting into a third shared
    helper.
    """
    sources = cli._resolve_sources(sources_arg)
    machines = [m.strip() for m in machines_arg.split(",") if m.strip()] if machines_arg else []

    # Record a harvest_runs row exactly as cli.py's cmd_harvest does (ticket 24, 5.1), so a
    # web-triggered harvest is recorded identically to a scheduled/CLI one - see
    # worklog/harvest_run.py.
    before = harvest_run.count_commits(db_path)
    started = harvest_run.utc_now()

    results = []
    for name in sources:
        argv = cli._build_harvest_argv(name, db_path, full, machines)
        module = cli._SOURCE_MODULES[name]
        rc = module.main(argv)
        results.append({"source": name, "rc": rc, "ok": rc == 0})

    # Phase 7 (ticket 52, 7.4): regenerate baseline project_profiles for any project whose
    # corpus_fingerprint changed this harvest - MIRRORS cli.cmd_harvest's post-loop step so a
    # web-triggered harvest builds profiles identically to a scheduled/CLI one. Fingerprint-gated
    # + never-raises, wrapped so a profile failure can never fail the harvest or the harvest_runs
    # recording below. Opens its own conn (each harvester main() opened + closed its own).
    try:
        pconn = dbmod.connect(db_path, check_same_thread=False)
        try:
            profile.refresh_all(pconn)
        finally:
            pconn.close()
    except Exception:  # noqa: BLE001 - a profile failure must not fail the harvest
        pass

    harvest_run.record(
        db_path,
        sources=sources,
        started_utc=started,
        finished_utc=harvest_run.utc_now(),
        commits_added=harvest_run.count_commits(db_path) - before,
        results=[(r["source"], r["rc"]) for r in results],
        full=full,
        machines=machines,
    )

    return {
        "sources": sources,
        "machines": machines,
        "full": full,
        "results": results,
        "ok": all(r["ok"] for r in results),
    }


@app.post("/api/harvest")
def api_harvest(full: bool = False, sources: str | None = None, machines: str | None = None):
    return _run_harvest(_db_path(), full=full, sources_arg=sources, machines_arg=machines)


# ------------------------------------------------------------------------------ narrate route
# ticket 25 (Phase 5, 5.2): optional prose narration behind the UI toggle. The SPA already holds
# the query result it rendered, so it POSTs that result back here to be narrated rather than
# re-running the query - `query.narrate()` (delegating to worklog/narration.py) is result-shaped,
# not query-shaped. Off by default in the UI; gated by AuthMiddleware like every other route.


class NarrateRequest(BaseModel):
    # The query-core result to narrate - any JSON shape the Section 7 endpoints return (a list of
    # rows, or a dict of tagged lists). Typed as Any so a list body (e.g. /api/recent's output) is
    # accepted as-is under the `result` key without a per-endpoint model.
    result: Any


@app.post("/api/narrate")
def api_narrate(body: NarrateRequest):
    """Return {"narration": <prose>|null}. null means the api-router is unconfigured or
    unreachable - the SPA shows a "narration unavailable" note and keeps the data (the ticket's
    graceful-degradation AC). This is a plain `def`, so FastAPI runs it in a worker thread and the
    blocking urllib call in narration.py never stalls the event loop (same rationale as
    _run_harvest above)."""
    return {"narration": query.narrate(body.result)}


# ------------------------------------------------------------------------------- report routes
# ticket 40 (Phase 6, 6.10): report generation over HTTP as a job+poll pair (not synchronous -
# see the module docstring's "Report generation" bullet for why the map-reduce agent run is
# backgrounded while every OTHER route stays synchronous). _REPORT_JOBS is an in-process dict
# (single uvicorn worker on the hub); each job is {"status","progress","result","detail"}.

_REPORT_JOBS: dict[str, dict] = {}


def _mirrors_root() -> str:
    """Bare-mirror root for report-time on-demand doc/manifest diffs (ticket 53, 7.5).
    Env override WORKLOG_MIRRORS_ROOT, else the hub default that the harvest CLI's
    --mirrors-root also defaults to. The web app runs on the hub where the mirrors live, so
    report-time diffs are DB reads + LOCAL git only (Phase 6 invariant); a missing mirror
    degrades to snapshot-only in build_slice (never raises)."""
    return os.environ.get("WORKLOG_MIRRORS_ROOT", "/var/lib/worklog/mirrors")


def _run_report_job(job_id, db_path, since, until, group, projects_list, family, narrate):
    """Worker-thread body for one POST /api/report job. Opens its OWN connection (the request's
    get_conn conn is already closed by the time this runs), builds the slice, runs the agent, and
    records the outcome under `job_id` in _REPORT_JOBS. Wrapped in try/except so any build_slice/
    DB failure becomes a pollable status:"error"+detail rather than an unobserved thread crash -
    report_agent.generate_report itself never raises (its graceful-degradation invariant), but the
    DB/slice path around it is guarded here.

    The SAME connection is passed to generate_report as `conn=` so the map/reduce response cache
    (report_cache, ticket 45) works from the Report page: a repeat run over an unchanged corpus
    replays the cached prose with zero api-router calls. Thread affinity is respected - this
    connection is opened BY the worker thread, used only on this thread start-to-finish, and
    closed here; it is never shared across threads."""
    conn = dbmod.connect(db_path, check_same_thread=False)
    try:
        slice_bundle = report.build_slice(
            conn, since, until, group=group, projects=projects_list, family=family,
            mirrors_root=_mirrors_root(),
        )
        data = {
            k: slice_bundle[k]
            for k in ("headline", "hours", "timeline", "cooccurrence", "cross_reference")
        }
        rep = report_agent.generate_report(
            slice_bundle,
            narrate=narrate,
            conn=conn,  # enables the report_cache (ticket 45); same-thread conn, see docstring
            progress=lambda m: _REPORT_JOBS[job_id]["progress"].append(m),
        )
        _REPORT_JOBS[job_id]["result"] = {
            "markdown": rep["markdown"],
            "narrated": rep["narrated"],
            "dropped": rep.get("dropped", []),
            "data": data,
        }
        _REPORT_JOBS[job_id]["status"] = "done"
    except Exception as e:  # noqa: BLE001 - a thread crash must become a pollable error, not a hang
        _REPORT_JOBS[job_id]["status"] = "error"
        _REPORT_JOBS[job_id]["detail"] = str(e)
    finally:
        conn.close()


@app.post("/api/report")
def api_report(
    since: str | None = None,
    until: str | None = None,
    group: str | None = None,
    projects: str | None = None,
    family: str | None = None,
    narrate: bool = True,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Start a report-generation job and return {"job_id", "status":"running"}. The selection is
    validated SYNCHRONOUSLY here (resolve_projects raises ValueError -> 400 on an unknown
    group/slug/family; a since>until window is likewise a 400) so bad input fails immediately via
    the module's ValueError handler, BEFORE any thread is spawned - only a valid request ever
    becomes a background job. See the module docstring's "Report generation" bullet for the
    job+poll rationale."""
    projects_list = [p.strip() for p in projects.split(",") if p.strip()] if projects else None

    # Validate up front so unknown selection / bad window is an immediate 400, not a deferred job
    # error (the resolved list itself is not needed here - the worker re-resolves via build_slice).
    query.resolve_projects(conn, group=group, projects=projects_list, family=family)
    if since and until and since > until:
        raise ValueError(f"since ({since}) is after until ({until})")

    job_id = uuid.uuid4().hex
    _REPORT_JOBS[job_id] = {"status": "running", "progress": [], "result": None, "detail": None}
    threading.Thread(
        target=_run_report_job,
        args=(job_id, _db_path(), since, until, group, projects_list, family, narrate),
        daemon=True,
    ).start()
    return {"job_id": job_id, "status": "running"}


@app.get("/api/report/{job_id}")
def api_report_status(job_id: str):
    """Poll a report job: returns its {status, progress, result, detail} snapshot. Unknown job_id
    -> 404 (rather than a phantom "running" job that never resolves)."""
    job = _REPORT_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown report job")
    return {
        "status": job["status"],
        "progress": job["progress"],
        "result": job["result"],
        "detail": job["detail"],
    }


# ------------------------------------------------------------------------- deep-dive routes
# Plan C, brief 10 (ticket 67): the deep-dive engine (worklog/deep_dive.py, Plans A/B) reached over
# HTTP behind AuthMiddleware. recon/draft/revise are LONG (a draft is a full-corpus dispatch that
# can take a couple of minutes) so - exactly like POST /api/report above - they do NOT block the
# request: each VALIDATES its selection synchronously (an unknown slug / unknown dive id is an
# immediate 400 via the ValueError handler, never a deferred job error), spawns a daemon thread
# running _run_deep_dive_job, and returns {job_id, status:"running"}; the client polls
# GET /api/deep-dive/job/{job_id}. recon is fast enough to have been synchronous, but it rides the
# SAME job+poll path so the SPA (brief 11) has ONE code path to write and maintain. _DEEP_DIVE_JOBS
# is the same in-process dict shape as _REPORT_JOBS, fine for the same reason (single uvicorn worker
# on the hub; a multi-worker deploy would need a shared store, called out not built). Each worker
# thread opens and closes its OWN connection and passes it to the engine so the response cache
# (report_cache) is live from the web path, mirroring _run_report_job.
#
# Route ordering: the literal-prefixed GETs (/job/{id}, /seed/{slug}) are registered before the
# generic /api/deep-dive/{slug}. They differ in segment count so Starlette would not confuse them
# regardless, but specific-before-generic is the clearer contract. All of these sit ABOVE the
# StaticFiles mount at the bottom, so /api/* always wins over the catch-all "/".

_DEEP_DIVE_JOBS: dict[str, dict] = {}


def _require_project(conn, slug: str) -> None:
    """Raise ValueError (-> 400) when `slug` is not a known project, so an unknown selection fails
    SYNCHRONOUSLY in the POST handler before any thread is spawned (acceptance #1), rather than
    surfacing as deep_dive.recon/draft's deferred ValueError inside the worker thread."""
    if conn.execute("SELECT 1 FROM projects WHERE project_slug = ?", (slug,)).fetchone() is None:
        raise ValueError(f"unknown project slug: {slug!r}")


def _dive_params_from_query(length, register, stack, audience, emphasis, format):
    """A DeepDiveParams from the knob query params (defaults match the CLI's deep-dive flags, so a
    bare call produces the canonical medium/balanced dive). Visibility is NOT a knob here - like the
    CLI it comes from the project's seed, applied in the worker before dispatch."""
    return deep_dive.make_params(
        length=length, register=register, stack=stack, audience=audience,
        emphasis=emphasis, format=format,
    )


def _parse_json_field(dive, key, empty):
    """Parse a stored JSON column (params_json / lint_json) back into an object, degrading to
    `empty` on a null/blank/malformed value (a stored dive should always be valid JSON, but a
    read path must never 500 on a bad row)."""
    raw = dive.get(key)
    if not raw:
        return empty
    try:
        val = json.loads(raw)
    except (ValueError, TypeError):
        return empty
    return val if isinstance(val, type(empty)) else empty


def _dive_public(dive) -> dict:
    """A stored deep_dives row as a JSON-friendly dict for the SPA: the FULL row (markdown + mdx)
    with params_json/lint_json parsed into objects and narrated coerced to a bool.

    For a recon row (kind="recon"), the markdown column is the recon result JSON, NOT prose - so a
    `recon` key carries that parsed result (deep_dive.rebuild_recon) and is None for a draft/revision.
    This lets the SPA render a recon selected from the version history as a recon CARD rather than
    mis-rendering its JSON blob as markdown (ticket 72)."""
    return {
        "id": dive.get("id"),
        "project_slug": dive.get("project_slug"),
        "created_utc": dive.get("created_utc"),
        "kind": dive.get("kind"),
        "parent_id": dive.get("parent_id"),
        "params": _parse_json_field(dive, "params_json", {}),
        "steer": dive.get("steer"),
        "prompt_version": dive.get("prompt_version"),
        "corpus_fingerprint": dive.get("corpus_fingerprint"),
        "markdown": dive.get("markdown"),
        "mdx": dive.get("mdx"),
        "lint": _parse_json_field(dive, "lint_json", []),
        "narrated": bool(dive.get("narrated")),
        "recon": deep_dive.rebuild_recon(dive) if dive.get("kind") == "recon" else None,
    }


def _dive_summary(dive, stale) -> dict:
    """A LIGHTWEIGHT history row (no markdown/mdx bodies) with the metadata a version list needs,
    plus this dive's own staleness. `stale` is passed in so the caller can compute the project's
    CURRENT corpus fingerprint ONCE and reuse it across the whole history."""
    return {
        "id": dive.get("id"),
        "created_utc": dive.get("created_utc"),
        "kind": dive.get("kind"),
        "parent_id": dive.get("parent_id"),
        "params": _parse_json_field(dive, "params_json", {}),
        "steer": dive.get("steer"),
        "prompt_version": dive.get("prompt_version"),
        "stale": stale,
    }


def _run_deep_dive_job(job_id, db_path, action, *, slug=None, dive_id=None, params=None,
                       params_overrides=None, steer="", since=None, until=None):
    """Worker-thread body for a recon/draft/revise job. Opens its OWN connection (the request's
    get_conn conn is already closed by the time this runs), runs the requested engine action,
    commits, and records the outcome under `job_id`. The SAME connection is passed to the engine so
    the response cache (report_cache) works from the web path - a repeat over an unchanged corpus
    replays cached prose with zero api-router calls (thread affinity respected: opened, used, and
    closed all on THIS thread, never shared). Wrapped in try/except so any DB/engine crash becomes a
    pollable status:"error"+detail rather than an unobserved thread hang.

    recon always produces a result (its deterministic half never fails), so a recon job is always
    "done". A draft/revise with no prose means the api-router would not resolve - the engine does
    NOT raise (its graceful-degradation invariant), but there is no artifact to render, so that is
    surfaced as status:"error" with the same message the CLI prints, giving the SPA a clean error
    instead of a phantom empty dive."""
    conn = dbmod.connect(db_path, check_same_thread=False)
    job = _DEEP_DIVE_JOBS[job_id]
    progress = lambda m: job["progress"].append(m)  # noqa: E731 - one-line progress sink
    try:
        if action in ("recon", "draft"):
            # Visibility rides in from the seed, exactly as cli.cmd_deep_dive does (it is not a knob).
            seed = store.get_seed(conn, slug)
            if seed and seed.get("visibility"):
                params.visibility = seed["visibility"]
            if action == "recon":
                result = deep_dive.recon(conn, slug, params=params, progress=progress)
            else:
                result = deep_dive.draft(
                    conn, slug, params, steer=steer, since=since, until=until, progress=progress,
                )
        elif action == "revise":
            result = deep_dive.revise(
                conn, dive_id, steer=steer, params_overrides=params_overrides, progress=progress,
            )
        else:  # defensive - never reached from the routes below
            raise ValueError(f"unknown deep-dive action: {action!r}")
        conn.commit()

        if action in ("draft", "revise") and not result.get("markdown"):
            # No prose. Word it by whether the router was configured: a configured-but-silent router
            # (a timeout, the ticket-73 failure mode) must not be mislabelled "not configured".
            job["detail"] = deep_dive.no_prose_message(result)
            job["status"] = "error"
        else:
            job["result"] = result
            job["status"] = "done"
    except Exception as e:  # noqa: BLE001 - a thread crash must become a pollable error, not a hang
        job["status"] = "error"
        job["detail"] = str(e)
    finally:
        conn.close()


def _start_deep_dive_job(action, **kwargs) -> dict:
    """Register a new deep-dive job and spawn its daemon worker thread; return {job_id, status}."""
    job_id = uuid.uuid4().hex
    _DEEP_DIVE_JOBS[job_id] = {
        "status": "running", "progress": [], "result": None, "detail": None
    }
    threading.Thread(
        target=_run_deep_dive_job,
        args=(job_id, _db_path(), action),
        kwargs=kwargs,
        daemon=True,
    ).start()
    return {"job_id": job_id, "status": "running"}


@app.post("/api/deep-dive/recon")
def api_deep_dive_recon(
    slug: str,
    length: str = "medium",
    register: str = "balanced",
    stack: str = "inline",
    audience: str = "client",
    emphasis: str = "",
    format: str = "md",
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Start a recon job for one project. Unknown slug -> immediate 400 (see _require_project),
    before any thread is spawned. Poll GET /api/deep-dive/job/{job_id}."""
    _require_project(conn, slug)
    params = _dive_params_from_query(length, register, stack, audience, emphasis, format)
    return _start_deep_dive_job("recon", slug=slug, params=params)


@app.post("/api/deep-dive")
def api_deep_dive_draft(
    slug: str,
    steer: str = "",
    length: str = "medium",
    register: str = "balanced",
    stack: str = "inline",
    audience: str = "client",
    emphasis: str = "",
    format: str = "md",
    since: str | None = None,
    until: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Start a draft job for one project. Unknown slug -> immediate 400. Poll the job endpoint."""
    _require_project(conn, slug)
    params = _dive_params_from_query(length, register, stack, audience, emphasis, format)
    return _start_deep_dive_job(
        "draft", slug=slug, params=params, steer=steer, since=since, until=until
    )


@app.post("/api/deep-dive/{dive_id}/revise")
def api_deep_dive_revise(
    dive_id: int,
    steer: str = "",
    length: str | None = None,
    register: str | None = None,
    stack: str | None = None,
    audience: str | None = None,
    emphasis: str | None = None,
    format: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Start a revision job against an existing dive. Unknown dive id -> immediate 400. Only the
    knob params the caller actually sends become params_overrides (an omitted knob keeps the PARENT
    dive's value, matching cli.cmd_deep_dive's revise path); a bare revise carries only the new
    steer. The new dive's parent_id is `dive_id`."""
    if store.get_dive(conn, dive_id) is None:
        raise ValueError(f"unknown dive id: {dive_id!r}")
    overrides = {
        k: v
        for k, v in (
            ("length", length), ("register", register), ("stack", stack),
            ("audience", audience), ("emphasis", emphasis), ("format", format),
        )
        if v is not None
    }
    return _start_deep_dive_job(
        "revise", dive_id=dive_id, params_overrides=overrides, steer=steer
    )


@app.get("/api/deep-dive/job/{job_id}")
def api_deep_dive_job(job_id: str):
    """Poll a deep-dive job: {status, progress, result, detail}, mirroring GET /api/report/{job_id}.
    Unknown job_id -> 404 (rather than a phantom "running" job that never resolves)."""
    job = _DEEP_DIVE_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown deep-dive job")
    return {
        "status": job["status"],
        "progress": job["progress"],
        "result": job["result"],
        "detail": job["detail"],
    }


class SeedRequest(BaseModel):
    """The editable origin-seed fields (all optional; a null field stores NULL for that column)."""
    visibility: str | None = None
    origin_note: str | None = None
    must_include: str | None = None
    must_avoid: str | None = None


@app.get("/api/deep-dive/seed/{slug}")
def api_deep_dive_seed_get(slug: str, conn: sqlite3.Connection = Depends(get_conn)):
    """The project's origin seed as {project_slug, visibility, origin_note, must_include,
    must_avoid, updated_utc}, or null when none is on file."""
    return store.get_seed(conn, slug)


@app.put("/api/deep-dive/seed/{slug}")
def api_deep_dive_seed_put(
    slug: str, body: SeedRequest, conn: sqlite3.Connection = Depends(get_conn)
):
    """Upsert the project's ONE origin seed (keyed on slug) and return the stored row (the
    round-trip GET the SPA re-renders from). updated_utc is stamped server-side."""
    store.upsert_seed(
        conn, slug,
        visibility=body.visibility, origin_note=body.origin_note,
        must_include=body.must_include, must_avoid=body.must_avoid,
        updated_utc=datetime.now(timezone.utc).isoformat(),
    )
    conn.commit()
    return store.get_seed(conn, slug)


@app.get("/api/deep-dive/dive/{dive_id}")
def api_deep_dive_by_id(dive_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    """One dive by id as the full public shape (markdown + mdx + parsed lint), for rendering a
    selected OLDER version from the version history (Plan C, brief 12). Unknown id -> 404. Four
    path segments, so it never collides with the 3-segment GET /api/deep-dive/{slug} below."""
    dive = store.get_dive(conn, dive_id)
    if dive is None:
        raise HTTPException(status_code=404, detail="unknown dive")
    return _dive_public(dive)


@app.get("/api/deep-dive/{slug}/staleness")
def api_deep_dive_staleness(slug: str, conn: sqlite3.Connection = Depends(get_conn)):
    """Staleness of the project's latest dive, what has landed since it was written, and the site's
    currently published mdx (Plan C, brief 12 - the staleness banner + the diff target).

    `stale` is whether the latest dive's stored corpus fingerprint differs from the project's
    CURRENT one (store.dive_is_stale); `dive_date` is that dive's created_utc; `landed_since` is
    query.landed_since over the interval (dive_date, now] - the commits, releases, and completed
    tickets the banner names. `published_dive` (meta) and `published_mdx` (raw text, for the diff)
    come from the site content map (deep_dive.load_site_content), or null when the project is not
    mapped / has no harvested published dive. `has_dive` is False when there is no DB dive at all -
    the banner then has nothing to report. The latest DIVE means the newest draft/revision (a recon
    row is not a dive page), so a recon written after a stale draft does not mask the draft's
    staleness. Four path segments; no collision with GET {slug}."""
    latest = store.latest_dive(conn, slug, kinds=("draft", "revision"))
    since = latest.get("created_utc") if latest else None
    site = deep_dive.load_site_content(conn, slug)  # never raises; None when unmapped
    published_dive = site.get("published_dive") if site else None
    published_mdx = site["dive"]["content"] if (site and site.get("dive")) else None
    return {
        "slug": slug,
        "has_dive": latest is not None,
        "stale": store.dive_is_stale(conn, latest) if latest else None,
        "dive_date": since,
        "landed_since": query.landed_since(conn, slug, since),
        "published_dive": published_dive,
        "published_mdx": published_mdx,
    }


@app.get("/api/deep-dive/{slug}")
def api_deep_dive_latest(slug: str, conn: sqlite3.Connection = Depends(get_conn)):
    """The current deep-dive state for a project: the latest DIVE (full, with its parsed lint), the
    latest stored RECON (reconstructed, with its own staleness), the latest dive's staleness, and the
    version history (newest first, metadata only - no bodies). `latest`/`stale` are null when the
    project has no draft/revision yet; `recon` is null when it has never been reconned. A
    never-generated or unknown slug returns the empty shape rather than 404 - the SPA drives this from
    /api/projects so the slug is always valid, and an empty state is exactly what a project with no
    dive should render.

    `latest` is the newest NON-recon row (a draft or revision) - the rendered dive page - NOT merely
    the newest row, because a recon written after a draft must not become the thing the SPA renders as
    prose. `recon` is the newest kind="recon" row rebuilt into a recon result (deep_dive.rebuild_recon)
    plus a `stale` flag, so the SPA can pull a STORED recon on project select and offer to refresh it
    when the corpus has moved (ticket 72).

    The project's CURRENT corpus fingerprint is computed ONCE and compared against each dive's stored
    fingerprint (the same comparison store.dive_is_stale makes) so the per-version staleness of a long
    history - and the recon's staleness - costs one fingerprint computation, not one per row."""
    dives = store.list_dives(conn, slug)  # newest first
    if not dives:
        return {"slug": slug, "latest": None, "recon": None, "lint": [], "stale": None,
                "history": []}
    current_fp = profile.compute_fingerprint(conn, slug)

    def _stale(d):  # mirrors store.dive_is_stale: a null/blank stored fingerprint is reported stale
        stored = d.get("corpus_fingerprint")
        return True if not stored else stored != current_fp

    latest = next((d for d in dives if d.get("kind") != "recon"), None)
    recon_row = next((d for d in dives if d.get("kind") == "recon"), None)
    recon = None
    if recon_row is not None:
        recon = deep_dive.rebuild_recon(recon_row)
        if recon is not None:
            recon["stored"] = True
            recon["stale"] = _stale(recon_row)
    return {
        "slug": slug,
        "latest": _dive_public(latest) if latest is not None else None,
        "recon": recon,
        "lint": _parse_json_field(latest, "lint_json", []) if latest is not None else [],
        "stale": _stale(latest) if latest is not None else None,
        "history": [_dive_summary(d, _stale(d)) for d in dives],
    }


# --------------------------------------------------------------------------------- static SPA
# ticket 21 (Phase 4.2): the build-free vanilla-JS SPA (worklog/static/index.html + css/ + js/)
# mounted at "/" - see the module docstring for why this is safe to add after every /api/*
# route above without shadowing them. `html=True` makes StaticFiles serve index.html both for
# "/" and for any other directory-style request, which is all this SPA needs since it does its
# own client-side hash routing rather than server-side paths per route.
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


# -------------------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    """`python -m worklog.web [--db PATH] [--host H] [--port P]`, matching this package's
    `python -m worklog.<module>` convention (see cli.py's module docstring for why that pattern
    was chosen over a console-script entry point). This is a convenience wrapper only - the
    hub's production invocation can equally be plain `uvicorn worklog.web:app --host ... --port
    ...`, since `app` is a plain module-level FastAPI instance; this wrapper just sets WORKLOG_DB
    from a --db flag before calling uvicorn.run() so local/dev use does not require exporting an
    env var by hand.
    """
    ap = argparse.ArgumentParser(prog="worklog.web", description="Throughline Worklog web API")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args(argv)

    os.environ["WORKLOG_DB"] = args.db
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
