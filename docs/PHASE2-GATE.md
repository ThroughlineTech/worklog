# Phase 2 acceptance gate (Plane + GitHub) - how to run the LIVE gate on the hub

Phase 2 has the same two layers as Phase 1 ([docs/ORACLE-GATE.md](ORACLE-GATE.md)): a HERMETIC
layer that runs in the normal test suite with no network, and a LIVE layer that must run on the
hub against the real Plane and GitHub APIs.

The hermetic tests validate the harvesters against a MOCKED transport (`FakePlane` /
`FakeGitHub`). A mock cannot prove the real API contract - it returns whatever the code asks
for. So "60 passed" does NOT mean the harvesters populate the tables from production data; only
the live gate below proves that. Run it before considering tickets 13/14/15 truly done.

## What the hermetic layer already proves (runs in CI: `python3 -m pytest -q`)

- **Plane** (`tests/test_harvest_plane.py`): projects are enumerated; work items map to
  `plane_tickets` with identifier/state/assignee/estimate/url/project_slug; state-change
  activities become `plane_events`; upserts are idempotent; the harvester falls back from
  `/issues/` to `/work-items/` (whichever the instance serves) and tolerates a 404 on the
  activity endpoint without crashing; incremental runs skip the activities fetch for tickets
  whose `updated_at` did not advance, and `--full` rebuilds them.
- **GitHub** (`tests/test_harvest_github.py`): repos are discovered (including repos not cloned
  anywhere), enriched with `github_full_name` / `is_fork` / `primary_language`; PRs and non-PR
  issues are stored (PR shadows filtered out); upserts are idempotent; incremental runs skip the
  per-repo language refetch, and `--full` refetches.
- **Secrets** (`tests/test_secrets.py`): the token/PAT are parsed from a dotenv file only.

## What ONLY the live gate can prove

These are exactly the things the fakes cannot catch, and the reasons Phase 2 is not "done" on
hermetic tests alone:

1. **Which work-item endpoint the deployed Plane serves** - `/issues/` vs `/work-items/`. The
   harvester probes both, but only a live call confirms one answers and that the response shape
   (state name, assignees, estimate, timestamps) matches what `upsert_ticket` reads.
2. **Whether the token API exposes issue activities at all.** If it 404s, `plane_events` stays
   empty by design (no crash) - but then AC "plane_events populated with state transitions"
   is UNMET and needs a different source (internal API / webhook). Only a live run reveals this.
3. **How many Plane projects fall through to `project_slug = NULL`.** Only `throughline` is
   mapped explicitly in `worklog.toml [plane.project_slugs]`; every other project relies on its
   name slugifying to a seeded slug. The live run below prints the unmapped projects so you can
   add the missing `[plane.project_slugs]` entries.
4. **That the GitHub PAT scope actually lists private/org repos and their PRs/issues.**

## Running the LIVE gate on the hub

Prereqs: `/etc/worklog/.env` on the hub holds `PLANE_API_TOKEN` (or `PLANE_API_KEY`),
optionally `PLANE_BASE_URL`, and `GITHUB_TOKEN` (repo:read). Both APIs reachable from the hub.

```sh
# on the hub, from the deployed worklog checkout, venv active
python3 -m worklog.init_db /var/lib/worklog/phase2.db

# 1. plane: enumerate ALL workspace projects, tickets, and state events
python3 -m worklog.harvest_plane /var/lib/worklog/phase2.db --full

# 2. github: repos + enrichment + PRs + issues
python3 -m worklog.harvest_github /var/lib/worklog/phase2.db --full

# 3. run the live assertions (skipped unless the db is pointed at)
WORKLOG_PHASE2_DB=/var/lib/worklog/phase2.db \
  python3 -m pytest -q tests/test_phase2_live.py

# 4. list any Plane projects that did NOT map to a project_slug (add them to worklog.toml)
sqlite3 /var/lib/worklog/phase2.db \
  "SELECT DISTINCT project FROM plane_tickets WHERE project_slug IS NULL;"
```

## Expected (live), with tolerance

| metric | expectation |
| --- | --- |
| Plane projects enumerated | >= the number of active projects in the `throughline` workspace |
| plane_tickets rows | > 0; this build project (90e5...) present among them |
| plane_events rows | > 0 IF the token API exposes activities (see risk #2); else document the gap |
| plane_tickets with NULL project_slug | list them; each is a missing `[plane.project_slugs]` map |
| github repos enriched (github_full_name NOT NULL) | > 0, includes repos not cloned on any machine |
| github_prs / github_issues rows | > 0 across the configured accounts |
| re-run without `--full` | adds no duplicate rows; far fewer API calls (incremental) |

The second re-run (no `--full`) is the incremental check: row counts must be unchanged and the
run must be materially cheaper (activities/languages skipped). `--full` always forces a complete
rescan; run it periodically so a ticket edited without a bumped `updated_at` is not missed.

## Last run (2026-07-08, hub LXC 111) - PASSED

- Plane: `projects=32, tickets=2719, events=6233, skipped_projects=10`; 21 projects have
  tickets, 0 tickets with a NULL project_slug (map completed in `worklog.toml`).
- GitHub: `repos=63, prs=89, issues=1`; 60 repos carry a primary_language.
- `tests/test_phase2_live.py`: 6 passed.
- Three defects the mocked tests could not catch, found and fixed on this run:
  1. Plane is behind Cloudflare -> default urllib User-Agent 403'd (error 1010). Both
     harvesters now send `User-Agent: worklog-harvester/1.0`.
  2. 10 of 32 workspace projects 403 on work-items (token is not a member). The harvester
     now skips a forbidden project (counts `skipped_projects`) instead of aborting.
  3. Transient 429/5xx are retried with backoff (Plane 403 is NOT retried - it is the
     permanent per-project denial in #2).

## Note on secrets

The harvesters read the token/PAT ONLY from `/etc/worklog/.env` (mode 0600, git-ignored). No
token is in source or in `worklog.toml`. The hermetic tests never touch the network; the live
gate is the only path that uses the real credentials, and it runs on the hub.
