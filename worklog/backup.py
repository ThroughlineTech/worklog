"""Online backup + retention for worklog.db (Phase 5 / ticket 26, 5.3).

worklog.db is the single portable artifact (docs/WORKFLOW.md), so backing it up on a schedule
is the whole disaster-recovery story. Kept in Python (stdlib-first, like the rest of the package)
rather than a shell `cp`, for two reasons:
  1. `sqlite3.Connection.backup()` is a CONSISTENT online backup - it copies a transactionally
     coherent snapshot even while the web app / harvest hold WAL locks. A plain `cp` of a live
     WAL database can capture a torn state (main file without the matching -wal), which restores
     to a corrupt db. The backup API is the supported way to copy a live SQLite db.
  2. The retention (keep-newest-N) and restore paths are then unit-testable with no external
     `sqlite3` CLI dependency.

Backups are gzipped and timestamped in UTC (`worklog-YYYYMMDDThhmmssZ.db.gz`); the UTC stamp
sorts lexicographically in chronological order, so retention is a simple "keep the N
newest-named files". Every backup is integrity-checked (`PRAGMA integrity_check`) before it is
kept, and a restore integrity-checks the result - so "backed up" always means "restorable",
which is the ticket's explicit ask.

Run as `python -m worklog.backup [--db PATH] [--dir DIR] [--keep N]` (the systemd
worklog-backup.service does exactly this); `--restore FILE` restores a backup over `--db`.
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = "worklog.db"
DEFAULT_DIR = "/var/backups/worklog"
DEFAULT_KEEP = 14

_PREFIX = "worklog-"
_SUFFIX = ".db.gz"
_STAMP_FMT = "%Y%m%dT%H%M%SZ"


def _utc_stamp(now: datetime | None = None) -> str:
    """UTC timestamp for a backup filename; injectable for deterministic tests."""
    now = now or datetime.now(timezone.utc)
    return now.strftime(_STAMP_FMT)


def online_backup(db_path, dest_path) -> None:
    """Copy `db_path` to `dest_path` via SQLite's online backup API (consistent under WAL)."""
    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(dest_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def integrity_ok(db_path) -> bool:
    """True iff `PRAGMA integrity_check` on `db_path` reports 'ok'.

    A file that is not a valid SQLite database (e.g. garbage restored from a corrupt archive)
    raises sqlite3.DatabaseError when queried - that is a failed check, not an error to
    propagate, so it returns False rather than raising.
    """
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row) and row[0] == "ok"
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return False


def list_backups(backups_dir) -> list[Path]:
    """Existing backup files, oldest first (UTC-stamped names sort chronologically)."""
    return sorted(Path(backups_dir).glob(f"{_PREFIX}*{_SUFFIX}"))


def prune(backups_dir, keep: int = DEFAULT_KEEP) -> list[Path]:
    """Delete all but the `keep` newest backups; return the paths removed.

    `keep < 0` disables pruning (keep everything). `keep == 0` removes them all.
    """
    if keep < 0:
        return []
    files = list_backups(backups_dir)
    if len(files) <= keep:
        return []
    to_remove = files[: len(files) - keep]
    for f in to_remove:
        f.unlink()
    return to_remove


def backup_db(db_path, backups_dir, keep: int = DEFAULT_KEEP, now: datetime | None = None) -> Path:
    """Make one integrity-checked, gzipped backup of `db_path` and enforce retention.

    Returns the path of the backup written. Raises RuntimeError if the snapshot fails its
    integrity check (so a bad backup is never silently kept, and never counts against retention).
    """
    backups_dir = Path(backups_dir)
    backups_dir.mkdir(parents=True, exist_ok=True)
    final = backups_dir / f"{_PREFIX}{_utc_stamp(now)}{_SUFFIX}"
    # Publish atomically: gzip into a sibling ".tmp" (excluded by the worklog-*.db.gz glob), then
    # os.replace into place. A crash mid-write then leaves only a .tmp, never a partial final that
    # retention would count as a real backup.
    tmp_gz = backups_dir / f"{final.name}.tmp"

    with tempfile.TemporaryDirectory() as td:
        tmp_db = Path(td) / "snapshot.db"
        online_backup(db_path, tmp_db)
        if not integrity_ok(tmp_db):
            raise RuntimeError(f"backup integrity_check failed for {db_path}")
        with open(tmp_db, "rb") as fin, gzip.open(tmp_gz, "wb") as fout:
            shutil.copyfileobj(fin, fout)
    os.replace(tmp_gz, final)

    prune(backups_dir, keep)
    return final


def restore(backup_path, db_path) -> None:
    """Restore a `.db.gz` backup over `db_path` (gunzip); verify the result's integrity.

    Safe against a corrupt archive: the backup is gunzipped to a sibling temp file and
    integrity-checked FIRST; only a valid snapshot is os.replace()d over `db_path`, so a bad
    backup raises without ever touching the live db. On success, any stale WAL sidecars
    (`db_path-wal` / `db_path-shm`) are removed so SQLite cannot recover old frames against the
    freshly restored file. The caller should still stop the web/harvest services first (see
    docs/DEPLOY-BACKUPS.md).
    """
    backup_path = Path(backup_path)
    db_path = Path(db_path)
    tmp = db_path.parent / f"{db_path.name}.restore-tmp"
    try:
        with gzip.open(backup_path, "rb") as fin, open(tmp, "wb") as fout:
            shutil.copyfileobj(fin, fout)
        if not integrity_ok(tmp):
            raise RuntimeError(
                f"backup failed integrity_check, refusing to restore over {db_path}: {backup_path}"
            )
        os.replace(tmp, db_path)
    finally:
        if tmp.exists():
            tmp.unlink()
    for sidecar in (f"{db_path}-wal", f"{db_path}-shm"):
        Path(sidecar).unlink(missing_ok=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="worklog.backup", description="Back up (or restore) worklog.db with retention."
    )
    ap.add_argument("--db", default=DEFAULT_DB, help=f"db path (default {DEFAULT_DB})")
    ap.add_argument("--dir", default=DEFAULT_DIR, help=f"backups dir (default {DEFAULT_DIR})")
    ap.add_argument("--keep", type=int, default=DEFAULT_KEEP,
                    help=f"how many backups to retain (default {DEFAULT_KEEP}; <0 = keep all)")
    ap.add_argument("--restore", metavar="FILE", default=None,
                    help="restore this backup over --db instead of making a backup")
    args = ap.parse_args(argv)

    if args.restore:
        restore(args.restore, args.db)
        print(f"restored {args.restore} -> {args.db} (integrity ok)")
        return 0

    path = backup_db(args.db, args.dir, keep=args.keep)
    kept = list_backups(args.dir)
    print(f"backup: {path} ({path.stat().st_size} bytes); retained {len(kept)} (keep={args.keep})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
