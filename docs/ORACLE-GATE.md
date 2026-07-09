# Phase 1 acceptance-oracle gate (Section 8) - how to run the LIVE gate on the hub

The Phase 1 gate has two layers. The HERMETIC layer runs in the normal test suite and needs
no machines; the LIVE layer must run on the hub against a real two-machine harvest.

## What the hermetic layer already proves (runs in CI: `python3 -m pytest -q`)

From the committed reconciliation fixture (`tests/fixtures/reconcile_oracle.json`, distilled
from the manual Section 8 reconciliation):

- distinct Dan active days = **118** (exact).
- focused-hours model reconciles to the monthly pattern **Feb 126 / Mar 264 / Apr 252 /
  May 196 / Jun 144 = ~982** (within rounding).
- the Section 8 fork/vendored repos are excluded and contribute **0** Dan commits.
- dev-windows-2 adds nothing to the union (its only local repo, `survey-smoketest7`, is excluded).
- the machine-split logic (shared / windows-only / mac-only via `commit_machines`) is verified
  on a synthetic dataset.

The union-by-SHA totals (6,941 / shared 4,881 / windows-only 1,586 / mac-only 474) are
SHA-level facts. They are NOT summable from the manifest (naive summation gives 7,506 / 7,853
because it double-counts merges and cross-repo duplicate SHAs). Only a real harvest that
unions by SHA collapses them - that is the live gate below.

## Running the LIVE gate on the hub

Prereqs (Phase 0 infra): the hub can `ssh` dev-windows + dev-mac non-interactively with the hub key,
`WORKLOG_SSH_KEY` is set in `/etc/worklog/.env`, and both machines are online.

```sh
# on the hub, from the deployed worklog checkout, venv active
export WORKLOG_SSH_KEY=/root/.ssh/worklog_ed25519
export LOCAL_TZ=America/Los_Angeles

# 1. fresh db, schema + seed
python3 -m worklog.init_db /var/lib/worklog/oracle.db

# 2. harvest dev-windows + dev-mac over the oracle window (SHA-union + provenance)
python3 -m worklog.harvest_git_ssh /var/lib/worklog/oracle.db \
        --since 2026-01-01 --until 2026-06-19 --machine dev-windows --machine dev-mac

# 3. print the oracle report
python3 -m worklog.oracle /var/lib/worklog/oracle.db --machine-a dev-windows --machine-b dev-mac

# 4. assert it within tolerance (the automated regression test)
WORKLOG_ORACLE_DB=/var/lib/worklog/oracle.db python3 -m pytest -q tests/test_oracle_gate.py::test_live_oracle_gate

# 5. prove adding dev-windows-2 does NOT increase the union total
python3 -m worklog.harvest_git_ssh /var/lib/worklog/oracle.db \
        --since 2026-01-01 --until 2026-06-19 --machine dev-windows-2
python3 -m worklog.oracle /var/lib/worklog/oracle.db   # union_dan_commits must be unchanged
```

## Expected (Section 8), with tolerance

| metric | target | tolerance |
| --- | --- | --- |
| union Dan commits | 6,941 | +/-12% |
| distinct active days | 118 | +/-3 |
| focused hours | ~982 | +/-15% |
| per-project top hours | Section 8 | +/-25% |
| excluded repos leaking into the credited union | 0 | exact |
| union after adding dev-windows-2 | unchanged | exact |
| shared / windows-only / mac-only | 4,881 / 1,586 / 474 | INFORMATIONAL (drift-sensitive) |

**The machine-split is NOT pinned to the snapshot.** The shared / windows-only / mac-only
partition depends on the exact sync state of both machines at one instant. It drifts two ways:
the machines converge over time (a June windows-only commit becomes "shared" the moment the Mac
fetches it), and `scan.sh` uses `git log --all`, which counts remote-tracking refs - so any repo
the Mac has fetched shows dev-windows's pushed commits as shared. A 2026-07-08 run produced shared
5,503 / windows-only 485 / mac-only 250 vs the 2026-06-18 snapshot's 4,881 / 1,586 / 474, while
union/active-days/hours/per-project all held within tolerance. The live gate therefore asserts
only that the split partitions the union and stays shared-dominated. For a snapshot-independent
split, use the git_mirror bare mirrors (Phase 2, once the GitHub PAT lands).

(The harvester intentionally STORES excluded-repo commits for provenance; the gate asserts
none of them leak into the credited Dan union - `oracle.report()["credited_excluded_leak"]`,
not the diagnostic `excluded_dan_commits_stored`.)

The tolerances acknowledge that the reconciliation was a point-in-time snapshot (2026-06-18);
the dev-machine repo inventory advances, so exact reproduction needs the machines pinned to
that snapshot. A same-day run of a dev-windows-only scan during Phase 1 build produced 6,073 Dan
commits / 119 active days for the dev-windows half (target ~6,467 / ~118) - the right ballpark, the
~6% gap being repo-inventory drift, not a logic defect. The mirror harvester (Phase 2, once
the GitHub PAT lands) gives a snapshot-independent path via bare mirrors.
