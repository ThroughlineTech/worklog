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
- **No auth, no CORS.** Deliberately out of scope: ticket 27 (Phase 4.4) owns login/admin. This
  module remains exactly the JSON API surface plus (ticket 21, Phase 4.2, added below) the
  static-file mount that serves the build-free vanilla-JS SPA living in worklog/static/ - a
  single additive `app.mount(...)` call at the bottom of this module, after every /api/* route
  is registered above it. Starlette's router matches routes in registration order, so the
  exact-path /api/* routes are always checked before the catch-all "/" mount even though the
  mount's prefix ("/") is technically a prefix of every path; nothing about the routes above
  changed to accommodate this. The SPA itself does its own client-side hash routing
  (#/dashboard, #/project/<slug>, ...), so no server-side SPA-fallback route is needed here -
  StaticFiles(html=True) serving index.html at "/" is sufficient.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import cli
from . import db as dbmod
from . import query

DEFAULT_DB = "worklog.db"
STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(
    title="Throughline Worklog API",
    description="Query surface over worklog.db (docs/WORKFLOW.md Section 7).",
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

    results = []
    for name in sources:
        argv = cli._build_harvest_argv(name, db_path, full, machines)
        module = cli._SOURCE_MODULES[name]
        rc = module.main(argv)
        results.append({"source": name, "rc": rc, "ok": rc == 0})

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
