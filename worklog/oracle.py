"""Section 8 acceptance-oracle metrics.

Two layers:
  - DB metrics (union / active-days / per-machine split / hours / exclusions) computed from a
    harvested worklog.db. These back the LIVE gate (a real two-machine harvest on the hub) and
    are reused by the Phase 3 query core.
  - Pure helpers (active-days-by-month, hours-from-days) used by the HERMETIC gate to
    reproduce the oracle's derived quantities (118 active days; ~982 focused hours) directly
    from the reconciliation source data, with no live machines.

The union-by-SHA totals (6,941 / shared 4,881 / windows-only 1,586 / mac-only 474) are
SHA-level facts that only a real two-machine harvest yields; the hermetic layer cannot and
does not fabricate them - it asserts what IS reproducible offline.
"""

from __future__ import annotations

import argparse
from collections import defaultdict


# ----------------------------------------------------------------- DB metrics

def union_dan_commits(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM v_dan_commits").fetchone()[0]


def active_days(conn) -> int:
    return conn.execute("SELECT active_days FROM v_dan_active_days").fetchone()[0]


def excluded_dan_commits(conn) -> int:
    """DIAGNOSTIC: Dan commits STORED under excluded repos. Expected to be > 0 - the ssh
    harvester stores every sha it sees (for provenance completeness); exclusion happens at
    the view layer. This is NOT the pass/fail invariant - use credited_excluded_leak."""
    return conn.execute(
        "SELECT COUNT(*) FROM commits c JOIN authors a ON a.email=c.author_email "
        "AND a.is_primary=1 JOIN repos r ON r.repo_id=c.repo_id "
        "WHERE c.is_merge=0 AND r.is_excluded=1").fetchone()[0]


def credited_excluded_leak(conn) -> int:
    """INVARIANT (must be 0): excluded-repo commits that leaked into Dan's CREDITED union.
    v_dan_commits filters is_excluded=0, so a nonzero value means the exclusion filter broke."""
    return conn.execute(
        "SELECT COUNT(*) FROM v_dan_commits d JOIN repos r ON r.repo_id=d.repo_id "
        "WHERE r.is_excluded=1").fetchone()[0]


def machine_split(conn, machine_a: str, machine_b: str) -> dict:
    """Split Dan's unique commits by provenance: seen on both, on A only, on B only."""
    def n(sql):
        return conn.execute(sql, (machine_a, machine_b)).fetchone()[0]
    shared = n("SELECT COUNT(*) FROM v_dan_commits d "
               "WHERE EXISTS(SELECT 1 FROM commit_machines WHERE sha=d.sha AND machine=?) "
               "AND EXISTS(SELECT 1 FROM commit_machines WHERE sha=d.sha AND machine=?)")
    a_only = n("SELECT COUNT(*) FROM v_dan_commits d "
               "WHERE EXISTS(SELECT 1 FROM commit_machines WHERE sha=d.sha AND machine=?) "
               "AND NOT EXISTS(SELECT 1 FROM commit_machines WHERE sha=d.sha AND machine=?)")
    b_only = n("SELECT COUNT(*) FROM v_dan_commits d "
               "WHERE NOT EXISTS(SELECT 1 FROM commit_machines WHERE sha=d.sha AND machine=?) "
               "AND EXISTS(SELECT 1 FROM commit_machines WHERE sha=d.sha AND machine=?)")
    return {"shared": shared, f"{machine_a}_only": a_only, f"{machine_b}_only": b_only}


def monthly_hours(conn) -> dict:
    return {m: round(h, 1) for m, h in conn.execute(
        "SELECT month, SUM(hours) FROM v_hours GROUP BY month HAVING SUM(hours) IS NOT NULL")}


def project_hours(conn) -> dict:
    return {p: round(h, 1) for p, h in conn.execute(
        "SELECT project_slug, SUM(hours) FROM v_hours GROUP BY project_slug "
        "HAVING SUM(hours) IS NOT NULL")}


def report(conn, machine_a: str, machine_b: str) -> dict:
    """Full oracle report. `machine_a`/`machine_b` are the two machine names to split
    provenance between - they are registry names from worklog.toml `[[machines]]`, not
    fixed values, so this is deliberately not defaulted to any particular install's hosts."""
    mh = monthly_hours(conn)
    return {
        "union_dan_commits": union_dan_commits(conn),
        "active_days": active_days(conn),
        "credited_excluded_leak": credited_excluded_leak(conn),   # must be 0
        "excluded_dan_commits_stored": excluded_dan_commits(conn),  # diagnostic (>0 ok)
        "machine_split": machine_split(conn, machine_a, machine_b),
        "monthly_hours": mh,
        "total_hours": round(sum(mh.values()), 1),
        "project_hours": project_hours(conn),
    }


# --------------------------------------------------------------- pure helpers

def union_active_days_by_month(active_date_lists) -> tuple[int, dict]:
    """Union many per-repo active-date lists -> (total distinct days, {YYYY-MM: distinct days})."""
    days: set[str] = set()
    for lst in active_date_lists:
        days.update(lst)
    by_month: dict[str, int] = defaultdict(int)
    for d in days:
        by_month[d[:7]] += 1
    return len(days), dict(by_month)


def hours_from_days(by_month: dict, factors: dict) -> tuple[dict, float]:
    """Apply intensity factors: {month: days} x factors -> ({month: hours}, total). Months
    without a factor contribute 0 focused hours (Section 5)."""
    hours = {m: round(days * factors[m], 1) for m, days in by_month.items() if m in factors}
    return hours, round(sum(hours.values()), 1)


# ------------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Print the Section 8 oracle report for a db.")
    ap.add_argument("db_path")
    ap.add_argument("--machine-a", required=True,
                    help="machine name (worklog.toml [[machines]].name) for the A side of the split")
    ap.add_argument("--machine-b", required=True,
                    help="machine name for the B side of the split")
    args = ap.parse_args(argv)
    from . import db as dbmod
    conn = dbmod.connect(args.db_path)
    rep = report(conn, args.machine_a, args.machine_b)
    import json
    print(json.dumps(rep, indent=2))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
