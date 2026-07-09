"""Phase 5 / ticket 26 (5.3): worklog.db backup, retention, and restore.

Covers worklog/backup.py: a consistent online snapshot round-trips its data (backed up ==
restorable, the ticket's AC), retention keeps the newest N, and the CLI backup/restore paths
work. Uses Python's stdlib sqlite3 for the backup itself, so no external `sqlite3` CLI is needed.
"""

import gzip
from datetime import datetime, timezone

import pytest

from worklog import backup
from worklog import db as dbmod


def _seed_db(path, rows=("s1", "s2", "s3")):
    """A migrated db with a repo + `rows` commits, so a backup has real content to preserve."""
    conn = dbmod.connect(path)
    dbmod.apply_migrations(conn)
    conn.execute("INSERT INTO repos(repo_id) VALUES ('r1')")
    conn.executemany("INSERT INTO commits(sha, repo_id) VALUES (?, 'r1')", [(s,) for s in rows])
    conn.commit()
    conn.close()
    return path


# ------------------------------------------------------------------- backup + restore


def test_backup_creates_gzipped_stamped_file(tmp_path):
    db = _seed_db(tmp_path / "worklog.db")
    dest = tmp_path / "backups"
    out = backup.backup_db(db, dest, keep=14, now=datetime(2026, 7, 9, 4, 30, tzinfo=timezone.utc))
    assert out.exists()
    assert out.name == "worklog-20260709T043000Z.db.gz"
    # it is really gzip (magic bytes) and non-trivial
    with open(out, "rb") as fh:
        assert fh.read(2) == b"\x1f\x8b"
    assert out.stat().st_size > 0


def test_backup_round_trips_data(tmp_path):
    db = _seed_db(tmp_path / "worklog.db", rows=("a", "b", "c", "d"))
    dest = tmp_path / "backups"
    out = backup.backup_db(db, dest, keep=14)

    restored = tmp_path / "restored.db"
    backup.restore(out, restored)

    assert backup.integrity_ok(restored)
    conn = dbmod.connect(restored)
    try:
        n = conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0]
    finally:
        conn.close()
    assert n == 4  # every commit survived the backup -> restore round trip


def test_backup_of_live_wal_db_is_consistent(tmp_path):
    # Open a WAL connection and leave uncommitted work pending, then back up: the online backup
    # must capture the last COMMITTED state, not the connection's dirty buffer or a torn WAL.
    db = _seed_db(tmp_path / "worklog.db", rows=("x", "y"))
    live = dbmod.connect(db)  # WAL mode (db.connect sets journal_mode=WAL)
    try:
        live.execute("INSERT INTO commits(sha, repo_id) VALUES ('uncommitted', 'r1')")  # NOT committed
        out = backup.backup_db(db, tmp_path / "backups", keep=14)
    finally:
        live.rollback()
        live.close()

    restored = tmp_path / "restored.db"
    backup.restore(out, restored)
    conn = dbmod.connect(restored)
    try:
        shas = {r[0] for r in conn.execute("SELECT sha FROM commits")}
    finally:
        conn.close()
    assert shas == {"x", "y"}  # committed rows present, the uncommitted one absent


# ------------------------------------------------------------------- retention


def test_retention_keeps_newest_n(tmp_path):
    db = _seed_db(tmp_path / "worklog.db")
    dest = tmp_path / "backups"
    # five backups at distinct UTC stamps; keep=2 should leave the two newest.
    made = []
    for day in range(1, 6):
        made.append(backup.backup_db(
            db, dest, keep=2, now=datetime(2026, 7, day, 4, 30, tzinfo=timezone.utc)
        ))
    remaining = [p.name for p in backup.list_backups(dest)]
    assert remaining == [made[-2].name, made[-1].name]  # only the two newest survive
    assert len(remaining) == 2


def test_prune_keep_negative_keeps_all(tmp_path):
    dest = tmp_path / "backups"
    dest.mkdir()
    for day in (1, 2, 3):
        (dest / f"worklog-2026070{day}T000000Z.db.gz").write_bytes(b"x")
    assert backup.prune(dest, keep=-1) == []
    assert len(backup.list_backups(dest)) == 3


# ------------------------------------------------------------------- restore integrity guard


def test_restore_rejects_corrupt_backup_without_clobbering(tmp_path):
    # A gzip file whose contents are NOT a valid sqlite db must fail restore's integrity check
    # AND leave any existing target db untouched (restore checks a temp copy, then os.replace).
    good = _seed_db(tmp_path / "target.db", rows=("keep1", "keep2"))
    bad = tmp_path / "worklog-20260709T000000Z.db.gz"
    with gzip.open(bad, "wb") as fh:
        fh.write(b"this is not a sqlite database")

    with pytest.raises(RuntimeError):
        backup.restore(bad, good)

    # the pre-existing db is intact - the corrupt archive never replaced it
    assert backup.integrity_ok(good)
    conn = dbmod.connect(good)
    try:
        assert conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0] == 2
    finally:
        conn.close()
    # no leftover temp file
    assert not (tmp_path / "target.db.restore-tmp").exists()


def test_backup_publish_is_atomic(tmp_path):
    # backup_db must not leave a ".tmp" behind, and only the final .db.gz is counted.
    db = _seed_db(tmp_path / "worklog.db")
    dest = tmp_path / "backups"
    out = backup.backup_db(db, dest, keep=14)
    tmp_files = list(dest.glob("*.tmp"))
    assert tmp_files == []
    assert backup.list_backups(dest) == [out]


# ------------------------------------------------------------------- CLI


def test_cli_backup_and_restore(tmp_path, capsys):
    db = _seed_db(tmp_path / "worklog.db", rows=("m", "n"))
    dest = tmp_path / "backups"

    rc = backup.main(["--db", str(db), "--dir", str(dest), "--keep", "5"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "backup:" in out and "retained 1" in out
    made = backup.list_backups(dest)
    assert len(made) == 1

    target = tmp_path / "restored.db"
    rc = backup.main(["--db", str(target), "--restore", str(made[0])])
    assert rc == 0
    assert "restored" in capsys.readouterr().out
    assert backup.integrity_ok(target)
