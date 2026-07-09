"""SQLite connection + a tiny idempotent migration runner.

Migrations are plain .sql files under worklog/migrations/, applied in filename order
(0001_*, 0002_*, ...). Applied versions are recorded in schema_migrations so a re-run
is a no-op; each migration also uses IF NOT EXISTS as belt-and-suspenders.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_VERSION_RE = re.compile(r"^(\d+)_")


def connect(db_path: str | os.PathLike, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open (creating if needed) a Worklog SQLite db with sane pragmas.

    `check_same_thread` defaults to sqlite3's own default (True) for every existing caller
    (CLI commands, harvesters, tests) - all single-threaded, one connection used start-to-
    finish on the thread that opened it. worklog/web.py's per-request `get_conn()` dependency
    passes `check_same_thread=False`: FastAPI dispatches a sync-def route's dependency setup,
    the route body, and the dependency's yield-teardown as separate `run_in_threadpool` calls,
    which anyio's worker pool does not guarantee land on the same OS thread - discovered via a
    real concurrent-request smoke test (ticket 21) where the Dashboard page's parallel
    `Promise.all` of three API calls intermittently 500'd with sqlite3.ProgrammingError
    ("created in thread X, this is thread Y") on `conn.close()`. This is safe because each
    request's connection is still only ever used by ONE thread AT A TIME, sequentially, within
    that single request's lifecycle - never concurrently by two threads at once - so disabling
    sqlite3's same-thread guard does not introduce real concurrent access to one connection.
    """
    conn = sqlite3.connect(str(db_path), check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "  version INTEGER PRIMARY KEY,"
        "  name TEXT,"
        "  applied_utc TEXT"
        ")"
    )


def _applied_versions(conn: sqlite3.Connection) -> set[int]:
    _ensure_migrations_table(conn)
    return {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}


def discover_migrations(migrations_dir: Path = MIGRATIONS_DIR) -> list[tuple[int, Path]]:
    """Return [(version, path), ...] sorted by version for every NNNN_*.sql file."""
    out: list[tuple[int, Path]] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        m = _VERSION_RE.match(path.name)
        if not m:
            continue
        out.append((int(m.group(1)), path))
    out.sort(key=lambda t: t[0])
    return out


def apply_migrations(
    conn: sqlite3.Connection,
    migrations_dir: Path = MIGRATIONS_DIR,
    now_utc: str | None = None,
) -> list[int]:
    """Apply every not-yet-applied migration in order. Returns the versions applied.

    now_utc is injectable so callers/tests avoid wall-clock nondeterminism; when None a
    UTC timestamp is stamped at apply time.
    """
    applied = _applied_versions(conn)
    newly: list[int] = []
    for version, path in discover_migrations(migrations_dir):
        if version in applied:
            continue
        sql = path.read_text(encoding="utf-8")
        stamp = now_utc if now_utc is not None else _utc_now()
        with conn:  # one transaction per migration
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_utc) VALUES (?,?,?)",
                (version, path.name, stamp),
            )
        newly.append(version)
    return newly


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
