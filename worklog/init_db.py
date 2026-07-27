"""Initialize (or upgrade) a Worklog SQLite db: apply migrations, then seed reference data.

Idempotent end to end - safe to run against a fresh path or an existing db.

    python3 -m worklog.init_db [DB_PATH] [--toml worklog.toml]
"""

from __future__ import annotations

import argparse
import sqlite3

from . import config as configmod
from . import db as dbmod
from . import seed as seedmod


def initialize(db_path: str, toml_path=None) -> tuple[sqlite3.Connection, list[int], dict]:
    """Apply migrations and seed. Returns (conn, applied_versions, seed_counts)."""
    cfg = configmod.load(toml_path) if toml_path else configmod.load()
    conn = dbmod.connect(db_path)
    applied = dbmod.apply_migrations(conn)
    counts = seedmod.seed(conn, cfg)
    return conn, applied, counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Initialize/upgrade the Worklog db.")
    ap.add_argument("db_path", nargs="?", default="worklog.db")
    ap.add_argument(
        "--toml", default=None,
        help="path to worklog.toml (default: WORKLOG_CONFIG, repo-root local copy, or hub copy)",
    )
    args = ap.parse_args(argv)

    conn, applied, counts = initialize(args.db_path, args.toml)
    print(f"db: {args.db_path}")
    print(f"migrations applied: {applied or 'none (already current)'}")
    print("seeded: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
