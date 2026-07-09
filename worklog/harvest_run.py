"""Record one row in `harvest_runs` per harvest invocation (Phase 5 / ticket 24, 5.1).

The `harvest_runs` table has existed since migration 0001 but nothing wrote to it until now.
Ticket 24's acceptance line "Harvest runs are recorded in harvest_runs" is satisfied by the
scheduled systemd harvest (`hub/systemd/worklog-harvest*.service`), which runs the same
`worklog ... harvest` CLI path that calls `record()` below; the web `POST /api/harvest` records
the same way so the two entrypoints do not diverge.

Kept as its own module (not folded into cli.py or store.py) so both cli.py's `cmd_harvest` and
web.py's `_run_harvest` can call it without a circular import: this module imports only
`worklog.db` + stdlib, never cli/web, so the "who imports whom" arrow only ever points here.

commits_added is measured as the delta of COUNT(*) over the `commits` table across the run
rather than summing each harvester's own returned count: it is the one number that is correct
regardless of how many sources ran, needs no change to the four harvesters' `main()` signatures
(none of which currently return a count to their caller), and naturally reflects union-by-SHA
(re-seen SHAs are INSERT OR IGNORE no-ops, so they do not inflate the delta).
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import datetime, timezone

from . import db as dbmod

_log = logging.getLogger(__name__)


def utc_now() -> str:
    """Current UTC timestamp, ISO-8601 - matches db.py's _utc_now() format."""
    return datetime.now(timezone.utc).isoformat()


def count_commits(db_path) -> int:
    """COUNT(*) over `commits`, tolerating a not-yet-migrated db.

    The before-count can run against a brand-new db path that no harvester has touched yet
    (the harvesters apply migrations themselves on first run - see any harvest_*.main()), so a
    missing `commits` table means "zero commits so far", not an error.
    """
    conn = dbmod.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def record(
    db_path,
    *,
    sources: list[str],
    started_utc: str,
    finished_utc: str,
    commits_added: int,
    results: list[tuple[str, int]],
    full: bool = False,
    machines: list[str] | None = None,
) -> str:
    """Insert one harvest_runs row and return its run_id.

    `results` is the [(source, exit_code), ...] the caller collected; it is summarized into the
    free-text `notes` column (e.g. "git_mirror=ok,plane=exit1,full") so a failed source is
    visible in the run record without a schema change. Best-effort: if the db has no
    harvest_runs table yet (should not happen post-harvest, since the harvesters migrate), the
    OperationalError is swallowed so recording never masks the harvest's own result.
    """
    machines = machines or []
    notes_bits = [f"{name}={'ok' if rc == 0 else f'exit{rc}'}" for name, rc in results]
    if full:
        notes_bits.append("full")
    if machines:
        notes_bits.append("machines=" + "+".join(machines))
    notes = ",".join(notes_bits)
    run_id = uuid.uuid4().hex

    conn = dbmod.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO harvest_runs(run_id, started_utc, finished_utc, sources, "
            "commits_added, notes) VALUES (?,?,?,?,?,?)",
            (run_id, started_utc, finished_utc, ",".join(sources), commits_added, notes),
        )
        conn.commit()
    except sqlite3.OperationalError as e:
        # Best-effort: never let a recording failure mask the harvest's own result. The expected
        # benign case is a not-yet-migrated db (no harvest_runs table); a real failure (e.g. a
        # locked db) still shouldn't crash the harvest, but log it so it is not a silent hole.
        _log.warning("could not record harvest_runs row (%s): %s", db_path, e)
    finally:
        conn.close()
    return run_id
