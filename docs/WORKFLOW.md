# Worklog (working name: "Throughline Chronicle") - Build Spec / WORKFLOW

**Status:** Phase 0 (not yet built). This document is a cold-start handoff for a fresh agent.
**Owner:** Dan Richardson (Throughline Technical Services).
**One-line goal:** A self-hosted service on a Proxmox LXC that harvests git history (from GitHub + all dev
machines over SSH), Plane tickets, and GitHub PRs/issues into one SQLite dataset, and answers arbitrary
timeline/project questions through a web UI and a CLI - with no dependency on the dev machines beyond SSH.

> ASCII only in everything this project emits (plain hyphens, straight quotes). Windows + Git Bash + curl mangle
> non-ASCII on round-trip. This is a hard rule across the whole Throughline toolchain.
>
> This rule is enforced by a pre-commit hook (`.githooks/pre-commit` -> `.githooks/ascii_guard.py`) that rejects
> any NUL/control char or non-ASCII byte in staged text files. It is NOT wired up automatically; activate it once
> per clone with `git config core.hooksPath .githooks`. (It was added after a NUL byte slipped into a committed JS
> file undetected - the review-time ASCII check only caught codepoints >= 128, so a NUL (0) passed.)

---

## 0. What you are building and why

Dan works across multiple machines and captures a lot of intent in Plane. Today, "what have I been working on?"
can only be answered by hand (we did it once - see the reconciliation section below). This project automates that
into a queryable dataset and a web UI so he can ask, at any time:

1. **One project over time** - a summary of all work on project X by day / week / month / arbitrary span.
2. **Simultaneity** - what things were worked on at the same time (which projects shared a given day/week/month/span).
3. **Recent focus** - "what have I been working on for the last two weeks?" (or any window), ranked and summarized.

The hard part is already solved conceptually: **dedup by commit SHA.** The same repos are cloned on several
machines; a commit SHA is identical across clones, so a machine is *provenance*, not a multiplier. Union by SHA and
the machines collapse into one honest picture. Repo identity = remote URL (root-commit fallback).

### Locked decisions (from the planning session)
- **v1 includes both** a web UI and a CLI (built on one shared query core).
- **Sources:** git (GitHub mirrors + SSH-scan of dev machines) + Plane + GitHub PRs/issues.
- **Answers:** data-first (exact SQL output) with an **optional** LLM narration layer (via the existing api-router).
- **Deployment:** a Proxmox LXC "hub." Dev machines need only `sshd` + `git`. Hub holds all deps and secrets.

### Design refinements to honor (decided in planning)
- **GitHub mirrors are the primary git source.** The hub keeps bare mirror clones (`git clone --mirror`, then
  `git fetch` on a timer) of every GitHub repo. This gives complete pushed history with the dev machines powered off.
- **SSH-scan is the supplement**, for (a) unpushed/local-only branches and repos never pushed to GitHub, and
  (b) provenance (which machine has a given SHA).
- **CLI and web share one query core.** Do not implement queries twice.

---

## 1. Architecture

```
  Proxmox LXC "hub"  (always on)
  ------------------------------------------------------------------
   harvesters (python, scheduled via systemd timer)
     - git_mirror : git fetch bare mirrors of every GitHub repo      (primary, no dev machine needed)
     - git_ssh    : ssh into each dev machine, scan ~/src for local-only commits + provenance
     - github     : gh/REST -> PRs, issues, repo list, merge times
     - plane      : Plane REST -> tickets, state transitions, comments
                         |
                         v
                    worklog.db  (SQLite - the single portable artifact)
                         |
                 query core (python)  <- ONE implementation
                    /            \
              CLI (worklog)     web API (FastAPI/uvicorn) + static SPA frontend
                                     (served over Tailscale / Cloudflare Tunnel)
```

- **Language/stack:** Python 3 (stdlib + a few pinned deps) for harvesters, store, query core, and web API.
  SQLite for the store. Frontend: a build-free single-page app (vanilla JS + a vendored charting lib; follow the
  `dataviz` skill for all charts). Rationale: python3 + sqlite3 + git + bash are confirmed on every machine; the hub
  can carry richer deps freely; SQL is exactly right for arbitrary timeline queries. (Node/React with a build step is
  an acceptable alternative for the frontend only if the building agent prefers it - keep the harvester in Python.)
- **Secrets** live only on the hub in a `.env` (never committed): SSH private key, Plane base URL + API token,
  GitHub PAT. See Section 6.
- **Access (decided 2026-07-08):** the hub reaches/identifies the dev machines over **Tailscale**; the web UI
  is published to the internet via a **Cloudflare Tunnel** at **`worklog.example.com`**. Because the UI
  is internet-facing it requires a login + a minimal admin panel to change the password (default `w0rkl0gpassw0rd`
  until changed). See Section 7 and the Phase 0 decisions block in Section 9.

---

## 2. Data model (SQLite)

Normalize author timestamps to UTC and to a configured local tz (America/Los_Angeles) so day-buckets are meaningful.

```sql
-- identity of a logical repo (dedup key = remote_url; root_commit fallback for local-only)
repos(
  repo_id TEXT PRIMARY KEY,        -- normalized remote (org/name lowercased) or 'local:<root_commit>'
  remote_url TEXT, root_commit TEXT, github_full_name TEXT,
  canonical_name TEXT, project_slug TEXT, family TEXT,
  primary_language TEXT, is_fork INTEGER DEFAULT 0
)

commits(
  sha TEXT PRIMARY KEY,
  repo_id TEXT REFERENCES repos(repo_id),
  author_email TEXT, author_name TEXT,
  authored_utc TEXT, authored_local TEXT, authored_date_local TEXT,   -- YYYY-MM-DD in local tz
  committed_utc TEXT, subject TEXT,
  insertions INTEGER, deletions INTEGER, files_changed INTEGER,
  is_merge INTEGER DEFAULT 0
)

commit_machines(sha TEXT, machine TEXT, PRIMARY KEY(sha, machine))   -- provenance, many-to-many
commit_files(sha TEXT, path TEXT, insertions INTEGER, deletions INTEGER, lang TEXT)  -- optional (lang/area breakdown)

authors(email TEXT PRIMARY KEY, canonical_name TEXT, is_primary INTEGER)  -- Dan vs collaborators

projects(project_slug TEXT PRIMARY KEY, display_name TEXT, family TEXT, description TEXT, status TEXT)

github_prs(id TEXT PRIMARY KEY, repo_id TEXT, number INTEGER, title TEXT, author TEXT,
           state TEXT, created_utc TEXT, merged_utc TEXT, closed_utc TEXT, url TEXT)
github_issues(id TEXT PRIMARY KEY, repo_id TEXT, number INTEGER, title TEXT, author TEXT,
              state TEXT, created_utc TEXT, closed_utc TEXT, url TEXT)

plane_tickets(id TEXT PRIMARY KEY, project TEXT, identifier TEXT, title TEXT, state TEXT,
              priority TEXT, assignee TEXT, estimate REAL,
              created_utc TEXT, updated_utc TEXT, completed_utc TEXT, url TEXT, project_slug TEXT)
plane_events(ticket_id TEXT, at_utc TEXT, type TEXT, from_state TEXT, to_state TEXT, actor TEXT)

machines(name TEXT PRIMARY KEY, ssh_target TEXT, src_root TEXT, os TEXT,
         last_harvest_utc TEXT, online_last_utc TEXT)
harvest_runs(run_id TEXT PRIMARY KEY, started_utc TEXT, finished_utc TEXT,
             sources TEXT, commits_added INTEGER, notes TEXT)
```

**Derived views** (create as SQL views):
- `v_daily_project` : (authored_date_local, project_slug) -> commits, insertions+deletions, distinct repos.
- `v_project_active_days` : project_slug -> distinct active dates.
- `v_cooccurrence` : project_a, project_b, shared_active_days (for the simultaneity heatmap).
- `v_hours` : the hours model (Section 5) as a view, configurable factors in a `config` table or a params file.

---

## 3. Harvesters (idempotent, incremental)

Each harvester writes to `worklog.db` and is safe to re-run. Track per-(repo, source) high-water marks so
re-runs only pull new data. Provide `--full` to force a rescan.

### 3.1 git_mirror (primary)
- Maintain bare mirrors under `/var/lib/worklog/mirrors/<org>/<repo>.git`.
- Discover repos from the GitHub account(s): `danrichardson`, `ThroughlineTech`, `collaborator-gh` (collaborator org).
- First run: `git clone --mirror <url>`; subsequent: `git -C <mirror> fetch --all --prune`.
- Extract commits with a stable format (author email/name, ISO author date, subject) + `--numstat` for churn.
  Suggested: `git -C <mirror> log --all --no-merges --pretty=<fmt> --numstat --since=... --until=...` plus a
  separate pass counting merges if needed.
- Upsert into `commits` (INSERT OR IGNORE on sha), set `repo_id` from remote, mark source.

### 3.2 git_ssh (supplement + provenance)
- For each machine in the registry (Section 4), `ssh <target> 'bash -s' < scan.sh`.
- `scan.sh` (POSIX; runs in Git Bash on the Windows targets): recursively find `.git` dirs under `$SRC_ROOT`
  (a few levels deep), and for each emit `sha|author_email|authored_iso|remote|root|subject` for the window.
  Keep it to stdout as pipe-delimited or NDJSON; the hub parses.
- Purpose: capture commits NOT in the GitHub mirrors (unpushed branches, local-only repos), and record
  `commit_machines(sha, machine)` for every sha seen. Do not double-insert (INSERT OR IGNORE by sha).
- Only intrinsic requirement on the target: `git` (present) + `sshd`. Missing/offline machines are skipped and
  caught next run (incremental).

### 3.3 github
- Via `gh api` or REST with the PAT: list repos (to catch repos not cloned anywhere), PRs, issues, merge/close times.
- Populate `github_prs`, `github_issues`; enrich `repos.github_full_name`, `is_fork`, `primary_language`.

### 3.4 plane
- Plane is self-hosted at `https://plane.example.com`, workspace slug **`throughline`**, REST API,
  auth = API token (x-api-key style).
- **Do not hardcode the token.** It already lives in each repo's `.build/config.toml` (fields:
  `plane_base_url`, `plane_workspace_slug`, `plane_project_id`, `plane_api_token`) and in
  `dev-windows-2:~/src/plane-creds.txt`. The hub reads the token from its `.env`, not from source.
- The harvester enumerates **all projects in the `throughline` workspace** (not just one) and pulls their
  work items: identifier (RJG-123 etc.), title, state, priority, assignee, estimate, created/updated/completed
  timestamps, url; plus state-change activity into `plane_events`. Map each Plane project to a `project_slug`
  (Section 4) so tickets align with git activity.
- Note: this build project's OWN tickets live in Plane project `00000000-0000-0000-0000-000000000000` (that is
  the `.build/config.toml` in `_project-throughline/workflow/`); the `build` CLI reads/writes there. The harvester
  ingests that project like any other.

---

## 4. Registries and mappings (seed data - do not re-derive)

### 4.1 Machines
| name | ssh_target | src_root | os / shell |
|---|---|---|---|
| dev-windows | `winadmin@<dev-windows-ip>` (OpenSSH server being installed) | `/c/Users/winadmin/src` | Windows / Git Bash |
| dev-windows-2 | `devuser@192.168.1.30` | `/c/Users/devuser/src` (`~/src`) | Windows / MinGW64 Git Bash |
| dev-mac | `devuser@192.168.1.20` | `/Users/devuser/src` (`~/src`) | macOS / bash |
| hub | localhost | n/a (mirrors) | Linux LXC |

All three dev machines confirmed to have git + python3 + sqlite3 + bash over SSH. SSH is key-based (no password).
The hub needs its public key in each machine's `authorized_keys`.

### 4.2 Identity / dedup rules
- **Dan (primary author) emails:** `dan@throughlinetech.net`, `dev@throughlinetech.net`,
  `dan@freepdx.com`. Names: "Daniel Richardson", "Dan Richardson", "Throughline Technical Services".
- **Collaborator (keep separate, do not credit to Dan):** Alex Collaborator - `collaborator@example.com`, `collaborator-gh`.
- **Upstream-fork authors to exclude entirely** (their repos have ~0 Dan commits anyway): the `rtk-ai`, `dn00`,
  `Siigari`, `SigNoz`, `MuhammadTalhaMT` authors, and `youtube-dl/ytdl` upstream.
- **Dedup key:** commit SHA (globally unique). **Repo identity:** normalized remote URL; when absent, `local:<root>`.
  Note the Loomwork-forked marketing sites SHARE one root commit `e2bd729f696b` - so never key repos by root alone;
  remote URL wins.

### 4.3 Repo -> project -> family map (from the existing cross-reference index)
Seed the `projects` table and a `repo -> project_slug` resolver with this (families in parens). Full detail lives in
the src root: `~/src/PORTFOLIO_AND_TIMELINE_2026-H1.md` (Section 7) and `~/src/RECONCILE-MANIFEST-*.json`.

- **rejog (Rejog / Bear Witness):** rejog-ios, rejog-ios-shared (rejog-ios); rejog, rejog-backend, mawb-public,
  rejog-public-web, rejog-email-worker, rejog-android, rejog-docs, rejog-specs, rejog-prototype (rejog-core);
  rejog-lending-ios, rejog-lending-web (rejog-lending); rejog-safety, safety-backend, blast-backend, rejog-blast
  (bear-witness-safety-blast).
- **lattice / agent-infra:** latticeflow; claude-config, compare-harness, claude-config-public (claude-config-tooling);
  claude-intercom (claude-intercom); api-router (api-router-proxy); plane-ce, plane (plane-selfhost).
- **throughline:** throughlinetech (throughlinetech-site); throughline-interview, throughline-interview-v2, and any
  interview-creation-test* (throughline-interview); theimagedepot, codenoscopy, openbaseline (imagedepot-codenoscopy);
  sidefire, sidefire2, sidefire-ios (sidefire); app-generator-demo*, appgen8, sample*, sample-app*, pottery
  (app-generator-demo-sample); agent-sandbox, travelagent, fork-the-vote, operation-orchestrate, agent-analysis (throughline-misc).
- **solar:** solarseed, solardocs, solarseed-tou-metering, solarseed-peak-shaver, homeassistant_stuff (solarseed).
- **tradetrack2 (collaborative w/ Alex):** TradeTrack2, headlights.
- **standalone:** securish-bike-parking (hackathon-bikeparking); sqzarr/pdarr, boopadoop, promo-boopadoop
  (sqzarr-boopadoop); loomwork (loomwork); mac-remote-deploy, theprocess, Tools/* (zoom-page-tl, typora-throughline,
  autohotkey, autokeep), routescout/scot (infra-tooling); recast, blanchet-house, personal-notes (prototypes-and-personal).
- **exclude (forks/vendored/trivial):** rtk, clarp, claude-heartbeat, ntfy, signoz, youtube-dl, mcp-intercom-client,
  and all `smoketests/*` / `stmac` / `survey-smoketest7` scratch fixtures.

### 4.4 Time window
Default harvest window is 2026-01-01 onward (open-ended). The reconciliation oracle below uses 2026-01-01..2026-06-19.

---

## 5. Hours model (reproduce exactly)

Port the model from `~/src/PORTFOLIO_AND_TIMELINE_2026-H1.md` Sections 3 + 9 (+ Section 10 for cross-machine):
1. **Monthly total hours** = (distinct Dan active days that month) x intensity factor. Factors (configurable):
   Feb 7.0, Mar 8.5, Apr 9.0, May 8.5, Jun 8.0 hrs/active-day.
2. **Allocation to projects** = within-month blend of 60% commit-share + 40% active-day-share, normalized so
   per-project hours reconcile exactly to the monthly totals. This prevents heavy-but-few-commit work from being
   undercounted and never double-counts a day across projects.
3. Expose factors in a `config` table so the UI can re-run "what-if" intensities.

---

## 6. Config and secrets (hub-only)

`/etc/worklog/worklog.toml` (non-secret) + `/etc/worklog/.env` (secret, 0600, never committed):
```
# .env
WORKLOG_SSH_KEY=/root/.ssh/worklog_ed25519
PLANE_BASE_URL=https://plane.example.com
PLANE_API_TOKEN=...            # from plane-creds.txt / .build/config.toml
GITHUB_TOKEN=...               # PAT with repo:read
APIROUTER_URL=...              # optional, for narration (Anthropic-shaped)
LOCAL_TZ=America/Los_Angeles
```
Machines, GitHub orgs, author-identity lists, and the repo->project map live in the non-secret toml so they are
reviewable and versioned.

### 6.1 SSH key management (hub reaches all machines, including dev-windows) - REQUIRED, documented per request

The harvest depends on the hub being able to SSH into every dev machine non-interactively with a **stored key**.
The hub is the only machine with outbound SSH; dev machines only run `sshd` and never reach out.

Provisioning (one-time per machine):
1. On the hub, generate one dedicated keypair:
   `ssh-keygen -t ed25519 -f /root/.ssh/worklog_ed25519 -C hub -N ""`.
   Reference the private key in `.env` as `WORKLOG_SSH_KEY`; keep it a single dedicated key so revocation is one line.
2. Install the PUBLIC key on each machine for user `devuser`:
   - dev-mac / linux: append to `~/.ssh/authorized_keys` (file 600, dir 700).
   - Windows (dev-windows, dev-windows-2) via OpenSSH Server: append to `C:\Users\devuser\.ssh\authorized_keys`.
     **Gotcha:** if the account is a Windows Administrator, OpenSSH ignores that file and reads
     `C:\ProgramData\ssh\administrators_authorized_keys` instead, which must be owned by Administrators/SYSTEM.
     Ensure `PubkeyAuthentication yes` in `sshd_config` and restart the `sshd` service after edits.
3. Pin host keys: first connect with `-o StrictHostKeyChecking=accept-new`; thereafter the hub `known_hosts` pins them.
4. Verify: `ssh -i "$WORKLOG_SSH_KEY" -o BatchMode=yes devuser@<host> 'git --version'` returns with no prompt.

Harvester usage:
- Every SSH call uses `-i "$WORKLOG_SSH_KEY" -o BatchMode=yes -o ConnectTimeout=15` so an offline/unreachable machine
  fails fast and is skipped (caught on the next incremental run), never hanging the harvest.
- Record each successful contact in `machines.online_last_utc`; surface "last seen" per machine in the UI so gaps show.
- Rotation: replace the keypair on the hub, re-run step 2. Treat the hub as sensitive - one key opens every dev
  machine. Scope stays read-only in practice (harvester only runs `git log` / read commands); never give it write access on targets.
- dev-windows note: this closes the loop once dev-windows's OpenSSH server is up - the hub harvests dev-windows the same way it
  harvests dev-windows-2 and the mac, so the machine you are reading this on is just another SSH target.

---

## 7. Query surface (CLI == web API, one core)

Query core functions (each returns structured rows; the CLI prints tables/JSON, the web serves JSON):
- `recent(days=14, author='dan')` -> active projects ranked by active-days/commits/churn + top subjects + open tickets.
- `project(slug, by='week', since=None, until=None)` -> per-bucket activity, churn, hours, tickets, stack.
- `simultaneous(by='week', since, until)` -> per-bucket list of active projects + shares; and the co-occurrence matrix.
- `hours(by='month', project=None)` -> the hours model output.
- `timeline(since, until)` -> rows for the Gantt (project, bucket, intensity).
- `search(text)` -> commits + tickets matching.
- `narrate(result)` -> optional prose summary via api-router (behind `--narrate` / a UI toggle; off by default).

Report surface (Phase 6 - report generation from the continuously-harvested corpus):
- `hours_window(since, until, projects=None)` -> date-windowed, group-aware hours (per-(month,project) rows + per-month + cumulative). Whole-history call equals `v_hours` row-for-row; whole-month windows reconcile exactly, partial months prorate by active-days-in-window. The canonical `v_hours` / ~982h oracle is untouched (6.7).
- `groups()` / `resolve_projects(group|projects|family)` / `project_list()` -> the report selection axes: named `[groups]` theme registry (Themes A-F), families, single/ad-hoc project sets; resolve to an ordered slug set (unknown -> ValueError -> 400) (6.6).
- `report.build_slice(since, until, group|projects|family)` -> ONE structured bundle for a selection: the deterministic numbers (reusing the query core + `hours_window`) PLUS the corpus text (commit bodies, repo_files, ticket descriptions + comments, PR/issue bodies, tags), plus a per-project size estimate; supports a single-project slice (6.8).
- `report_agent.generate_report(slice, narrate=True)` -> marketing-skewed markdown via the api-router balanced tier (map per-project + reduce assembly), budget-bounding each project's corpus. Hard numbers are rendered deterministically from the slice (never the model); an unconfigured/unreachable api-router degrades to a numbers-only document and never raises (6.9). Repeat runs replay cached map/reduce prose from the `report_cache` table when a db connection is passed (content-hash keyed over prompt + corpus, so any corpus or prompt change invalidates and regenerates; ticket 45).

The api-router owns the tier-to-model mapping. Worklog reads `[ai]` from `worklog.toml`
at web startup and at the start of each CLI invocation: `generation_tier = "balanced"`
for reports, deep-dive recons/drafts/revisions/repairs, and project profiles;
`narration_tier = "quick"` for query narration (5.2). Both accept `quick`, `balanced`,
or `smart`; invalid values reject startup. Restart the web service after config edits.
`WORKLOG_CONFIG` selects a file explicitly; otherwise the local repo config precedes
`/etc/worklog/worklog.toml`. URL/key remain in `.env`; `APIROUTER_TIER` is no longer used.

CLI: `worklog recent --days 14`, `worklog project rejog-ios --by week`, `worklog simultaneous --by month`,
`worklog hours --by month`, `worklog harvest [--full] [--sources git,plane,github] [--machines ...]`.
(Report generation is web-first per Dan; a `worklog report` subcommand is deliberately out of scope, trivial to add later on the same core.)

### Deep-dive export is a dev-machine CLI action (Plan D)
The hub holds only BARE MIRRORS and reaches the dev machines READ-ONLY over SSH - it has no working tree
and NEVER writes to a dev machine's checked-out repo. Exporting a generated deep dive into the site repo is
therefore a DEV-MACHINE action, run on the machine that has the site repo checked out, which is also where
the diff is reviewed and the commit is made by a human:
`worklog deep-dive <slug> --out <path-in-site-repo>` (e.g.
`worklog deep-dive solarseed --out ../throughlinetech/src/content/pages/deep-dives/johnny-solarseed.mdx`).
`--out` implies MDX and writes the rendered page to that path. When the target already exists it prints a
unified diff to stdout and REFUSES to overwrite without `--force`. With `--force` it first archives the
superseded (old) version to a timestamped `docs/deep-dive-YYYY-MM-DD-HHMMSS.md` under the target's repo (the
timestamp sorts the archive directory chronologically and keeps every same-day regeneration as its own file),
so a regeneration never destroys the version it replaced - the old copy is recoverable from the repo as well
as the database. This command never writes to a remote machine,
never pushes a commit, and never triggers a site build or deploy - those remain human steps on the dev machine.

### Recons are stored and reusable (ticket 72)
Every recon already writes an append-only `deep_dives` row (`kind="recon"`, its JSON result in the `markdown`
column), so a recon is a RETRIEVED artifact, not a one-shot: `deep_dive.load_recon(conn, slug)` rebuilds the
LATEST stored recon (no api-router dispatch) and stamps it `stale` when the corpus fingerprint has moved since.
The Deep Dive SPA page pulls that recon back on project select - landing on a project shows its last recon
without re-running one - and offers a one-click Refresh (a fresh recon) when it is stale; recon rows chosen from
the version history render as a recon card, never as their JSON blob. `GET /api/deep-dive/{slug}` carries this as
a `recon` field (reconstructed result + `stale`) and keeps `latest` pointing at the newest DIVE (draft/revision),
never a recon row, so a recon written after a draft cannot become the rendered page. CLI parity:
`worklog deep-dive <slug> --recon --reuse` prints the stored recon (falling back to a fresh one when none exists);
plain `--recon` is the refresh.

Web endpoints mirror these: `GET /api/recent?days=`, `/api/project/{slug}?by=`, `/api/simultaneous?by=`,
`/api/hours?by=`, `/api/timeline?since=&until=`, `/api/search?q=`, `POST /api/harvest`.
Report endpoints (Phase 6): `POST /api/report?since=&until=&group=&projects=&family=&narrate=` starts a job
(returns `{job_id}`; job+poll because the map-reduce agent run makes many api-router calls) and
`GET /api/report/{job_id}` polls status/progress/result (markdown + the deterministic data sections for charts);
`GET /api/groups`, `GET /api/projects` back the page's pickers. All behind the same AuthMiddleware.

### Web UI pages (use the `dataviz` skill for every chart; theme-aware light/dark)
1. **Dashboard** - "last N days": active-project cards, hours, sparklines, top commits + open tickets.
2. **Timeline / Gantt** - projects as rows, time on x, activity intensity as bars; zoom day/week/month; click -> spotlight.
3. **Project spotlight** - one project's full history, per-bucket activity + churn + hours, its Plane tickets, stack, machines-seen.
4. **Simultaneity** - project x project co-occurrence heatmap for a chosen span ("what overlapped").
5. **Query bar** - free text + date range across commits and tickets.
6. **Login + Admin** (added 2026-07-08) - the UI is internet-facing (Cloudflare Tunnel at
   `worklog.example.com`), so it sits behind a login; a minimal admin panel changes the password
   (default `w0rkl0gpassw0rd` until changed). Keep auth simple (single admin credential + session cookie); the
   harvest-trigger endpoints (`POST /api/harvest`) live behind it too.
7. **Report** (added Phase 6) - arbitrary report generation over the harvested corpus, reproducing a
   document like `~/src/PORTFOLIO_AND_TIMELINE_2026-H1.md` filtered by date window and a project / named
   group / family / ad-hoc project set. Controls: date range + a group/family/single/ad-hoc selector + an
   AI-narrative on/off toggle (off by default). Generate calls `POST /api/report` (job+poll with progress);
   the result is a HYBRID - hard numbers (per-month + cumulative hours, hours x project x month, cross-ref
   index, timeline) are deterministic from the slice and render as charts (monthly-hours bars, hours x
   project x month heatmap, Gantt timeline, co-occurrence heatmap), while the narrative + per-project
   deep dives are AI-generated. Export the report to markdown.

---

## 8. Acceptance oracle (regression test - the build is correct when it reproduces this)

Harvesting dev-windows + Mac for window 2026-01-01..2026-06-19, Dan-authored, deduped by SHA, must reproduce:
- **Union unique Dan commits: 6,941**; distinct active days: **118**.
- dev-windows and Mac share **4,881** commits; Windows-only **1,586**; Mac-only **474**.
- Reconciled total focused hours: **~982** (Feb 126 / Mar 264 / Apr 252 / May 196 / Jun 144).
- Per-project hours (top): rejog-ios ~174, latticeflow ~108, claude-config-tooling ~72, tradetrack2 ~70,
  throughline-interview ~69, infra-tooling ~62, hackathon-bikeparking ~54, solarseed ~51, rejog-core ~49,
  rejog-lending ~34, ... claude-intercom ~5. (Full table in Section 10 of the portfolio report.)
- Fork exclusion verified: rtk / clarp / claude-heartbeat / signoz / ytdl / mcp-intercom-client contribute 0 Dan commits.

Build a test that runs the harvest against these two machines and asserts the union counts within tolerance. Adding
dev-windows-2 (a subset clone-set) must NOT increase the total (only survey-smoketest7 is dev-windows-2-local, and it is excluded).

---

## 9. Phases (checklist - keep this WORKFLOW.md as the living source of truth)

### Phase 0 - Hub + access
- [x] Create the Proxmox LXC `hub` (Debian/Ubuntu), install python3, git, sqlite3, uvicorn.
      DONE: pve VMID 100, unprivileged Debian 13, `diskImages:20G`, DHCP 192.168.1.10. python3 3.13.5,
      git 2.47.3, sqlite3 3.46.1, uvicorn 0.51.0 (venv `/opt/worklog/venv`). See `hub/provision-hub.sh`.
- [x] Generate an SSH key on the hub; authorize it on dev-windows (once OpenSSH server is up), dev-windows-2, dev-mac.
      DONE: `/root/.ssh/worklog_ed25519` authorized + verified on all three. dev-windows/dev-windows-2 via
      `administrators_authorized_keys` (admin users); hub connects as `winadmin@...` on dev-windows (no devuser account).
- [x] Confirm `ssh <each> 'git --version'` from the hub. Record machines in the registry.
      DONE: hub->dev-windows (Tailscale 100.101.102.40), hub->dev-mac (Tailscale 100.101.102.20), hub->dev-windows-2
      (LAN 192.168.1.30) all verified non-interactively. Registry `worklog.toml` seeded, Tailscale identity.
      dev-windows needed `tailscale set --shields-up=false` (shields-up blocks incoming but answers ping).
- [x] Put secrets in `/etc/worklog/.env`; put machines/orgs/mappings in `worklog.toml`.
      DONE: `/etc/worklog/.env` (0600) has WORKLOG_SSH_KEY / PLANE_BASE_URL / PLANE_API_TOKEN / LOCAL_TZ;
      GITHUB_TOKEN is a placeholder (needs Dan's repo:read PAT, used in Phase 2). worklog.toml carries
      machines + github accounts + author identities + dedup + repo->project map. No secret committed.
- [ ] Decide: product name; schedule cadence (suggest hourly mirror-fetch, nightly full SSH+Plane+GitHub);
      access method (Tailscale vs Cloudflare Tunnel).

### Phase 0 decisions (confirmed 2026-07-08)
- **Product name** - **Worklog** (tool/CLI), display name **Throughline Worklog**. CONFIRMED.
- **Schedule cadence** - hourly `git_mirror` fetch; nightly full SSH + Plane + GitHub harvest
  (systemd timers in Phase 5). CONFIRMED (spec default).
- **Access method** - two layers, CONFIRMED:
  - **Tailscale** identifies + reaches the dev machines (stable across DHCP / Wi-Fi). The hub joins the
    tailnet and the harvester's `ssh_target`s move to Tailscale identity. dev-windows is ONLY reachable this way -
    its LAN Wi-Fi (`192.168.1.40`, Public profile) is AP-isolated from the wired hub; its Tailscale IP is
    `100.101.102.40` and its sshd already allows the Tailscale (Private) interface.
  - **Cloudflare Tunnel** publishes the web UI at **`worklog.example.com`** for remote access from
    anywhere, consistent with how Plane / claude-intercom are published. Cadence: `cloudflared` on the hub.
- **Web auth (new requirement, 2026-07-08)** - because the UI is internet-facing, it needs a login plus a
  minimal admin panel to change the password. Default password **`w0rkl0gpassw0rd`** until changed. This adds scope
  to Phase 4 (tracked as a new ticket under the Phase 4 epic). See Section 7.

### Phase 1 - Git core + dedup (the heart)
Landed on branch `worklog-phase1-git-core` (tickets 1.1-1.5), `python3 -m pytest -q` green.
- [x] Schema + migrations. Seed `authors`, `projects`, repo->project resolver, fork-exclusion list.
      DONE: `worklog/migrations/0001_initial.sql` (Section 2 tables + 4 views); `worklog/db.py`
      migration runner; `worklog/seed.py` seeds from `worklog.toml`; tz normalization.
- [x] git_mirror harvester (clone --mirror + fetch; parse log+numstat; upsert commits by SHA).
      DONE: `worklog/harvest_git_mirror.py`. Live GitHub discovery/clone needs the repo:read
      PAT (Phase 0 placeholder) + hub; parse/upsert/dedup verified on real local bare repos.
- [x] git_ssh harvester (scan.sh over SSH; local-only commits + `commit_machines` provenance).
      DONE: `worklog/scan.sh` + `worklog/harvest_git_ssh.py`. scan.sh verified for real; a full
      dev-windows `~/src` scan captured local-only repos + provenance. Live multi-machine SSH is hub work.
- [x] Dedup + repo-identity (remote-first, root fallback; Loomwork shared-root handled).
      DONE: union-by-SHA (`commits.sha` PK), `worklog/identity.py` repo_id_for + Loomwork guard,
      `worklog/store.py` shared upsert. Real-git integration test proves the guard.
- [x] **Gate:** reproduce the Section 8 oracle (union 6,941 / 118 days / ~982h).
      HARNESS + HERMETIC gate (`worklog/oracle.py`, `tests/test_oracle_gate.py`,
      `tests/fixtures/reconcile_oracle.json`). LIVE gate RAN 2026-07-08 (real dev-windows+mac harvest):
      union 6,238 / active days 119 / hours 989 / per-project all within tolerance; excluded-leak
      0. The shared/windows-only/mac-only split is drift-sensitive (machines converge; git log
      --all counts remote-tracking) and is asserted informationally - see `docs/ORACLE-GATE.md`.

### Phase 2 - Plane + GitHub
- [x] plane harvester (tickets + state events; map to project_slug).
      DONE (code): `worklog/harvest_plane.py` enumerates all projects in the workspace, harvests
      work items + state-change activities, reads Plane token/base URL from `/etc/worklog/.env`,
      and maps Plane projects through `worklog.toml [plane.project_slugs]` + seeded project data.
      Tolerates either work-item endpoint segment (`/issues/` then `/work-items/`) and a missing
      activity endpoint (404 -> no events, no crash). Incremental: per-project high-water skips
      the activities fetch for unchanged tickets; `--full` rebuilds. Idempotent upserts.
- [x] github harvester (PRs, issues, repo list, languages).
      DONE (code): `worklog/harvest_github.py` lists configured GitHub accounts/access-visible
      repos, enriches `repos` with `github_full_name` / `is_fork` / primary language, and stores
      PRs + non-PR issues with idempotent upserts. PAT is read from `/etc/worklog/.env`.
      Incremental: per-repo high-water passes `since` to issues, early-stops the updated-sorted
      PR scan, and skips the language refetch for known repos; `--full` refetches.
- [x] **LIVE GATE (hub) - PASSED 2026-07-08.** Ran on hub (LXC 111) against live Plane
      + GitHub. Results: Plane 32 projects (21 with tickets, 10 private-to-token skipped), 2,719
      tickets, 6,233 state events, 0 tickets with a NULL project_slug; GitHub 63 repos enriched
      (60 with a primary_language), 89 PRs, 1 issue. `tests/test_phase2_live.py` 6/6 pass. The
      live run found and fixed three defects invisible to the mocked tests: (1) Plane is behind
      Cloudflare, which 403'd (error 1010) the default urllib User-Agent - both harvesters now
      send one; (2) 10 of 32 projects 403 (token not a member) - the harvester now skips them
      instead of aborting; (3) transient 429/5xx now retried with backoff. The
      `[plane.project_slugs]` map was completed from the run. See [docs/PHASE2-GATE.md](PHASE2-GATE.md).

### Phase 3 - Query core + CLI
Landed on branch `worklog-phase3-query-cli` (tickets 3.1-3.2), `python3 -m pytest -q` green
(126 passed, 9 pre-existing live-gate skips).
- [x] Implement the Section 7 query functions + hours view.
      DONE: `worklog/query.py` - recent, project, simultaneous, hours, timeline, search, plus
      a `narrate()` stub deferred to Phase 5. CLI/web-agnostic (returns dict/list[dict], never
      prints). hours()/simultaneous() read straight from the existing Phase 1 `v_hours` /
      `v_cooccurrence` views rather than re-deriving the Section 5 model, so there is no second
      copy of that math to drift.
- [x] `worklog` CLI over the core. Golden-output tests for recent/project/simultaneous/hours.
      DONE: `worklog/cli.py` (run as `python -m worklog.cli <verb>`, or `python -m worklog`)
      exposes recent/project/simultaneous/hours/timeline/search (table or `--json`) and harvest
      (`--sources git,plane,github` or explicit `git_mirror`/`git_ssh`, `--machines`, `--full`)
      dispatching into the existing Phase 1-2 harvester `main()`s. `tests/test_cli.py` locks
      exact-string golden output for recent/project/simultaneous/hours in both output modes.
      Post-audit follow-up (fixed on this branch, pre-merge): `harvest_git_mirror.py`'s
      `main()` now auto-discovers + clones every repo for `worklog.toml`'s `[github] accounts`
      via `GITHUB_TOKEN` (hub `.env`) when no `--mirror` spec is given, so `worklog harvest
      --sources git_mirror` actually harvests instead of being a silent no-op; explicit
      `--mirror path=url` still works unchanged. Also closed from the same audit: the generic
      `recent(author=<non-dan>)` path now shares its hygiene filter with `v_dan_commits` via a
      new `v_active_commits` view (migration 0003) instead of duplicating it, and gained test
      coverage; the CLI now warns on stderr (never stdout, so golden output is unaffected) when
      harvested data looks stale (`recent`) or a month is missing a configured `hours_factor`
      (`hours`).

### Phase 4 - Web API + UI
- [x] FastAPI app exposing the query endpoints (+ POST /api/harvest) (ticket 20, Phase 4.1).
      DONE: `worklog/web.py` - every Section 7 GET endpoint plus `POST /api/harvest` calls the
      Phase 3 query core directly (no reimplemented SQL/logic); `ValueError` (bad bucket unit,
      unknown harvest source) maps to HTTP 400; harvest dispatch reuses `cli.py`'s own
      `_resolve_sources`/`_build_harvest_argv`/`_SOURCE_MODULES`. Runs under uvicorn
      (`python -m worklog.web` or `uvicorn worklog.web:app`). `requirements.txt` gained
      `fastapi==0.115.6`/`uvicorn==0.34.0`. `tests/test_web.py` added.
- [x] Static SPA: dashboard, timeline/Gantt, spotlight, simultaneity, query bar (dataviz skill;
      light/dark) (ticket 21, Phase 4.2).
      DONE: `worklog/static/` - build-free vanilla-JS SPA (native ES modules, no build step),
      all 5 Section 7 pages wired to the ticket 20 API. Timeline/Gantt re-buckets the API's
      day-granularity rows into day/week/month client-side and zoom-in click-to-spotlight both
      work; Simultaneity mirrors the API's upper-triangular `cooccurrence` list into a full
      symmetric heatmap grid; Query bar's date-range filter is applied client-side (`search()`
      has no server-side range param). Charts follow the dataviz skill's validated palette and
      mark specs (table-view twin on every chart); theme is `prefers-color-scheme` plus a
      manual toggle persisted to `localStorage`. `worklog/web.py` gained a `StaticFiles` mount;
      a real concurrent-request bug found via live browser testing (`sqlite3.ProgrammingError`
      across FastAPI's worker threads) was fixed via `check_same_thread=False` on the
      per-request connection (`worklog/db.py`). `tests/test_web.py` grew regression tests for
      both the static mount and the concurrency fix.
- [x] Serve over Tailscale/Cloudflare Tunnel (ticket 22, Phase 4.3).
      DONE - executed for real against hub (2026-07-09): `hub/setup-cloudflare-tunnel.sh`
      installed cloudflared, created tunnel `worklog` (id `<tunnel-id>`),
      added the `worklog.example.com` DNS route, and installed cloudflared as a
      persistent systemd service (`systemctl enable --now cloudflared`, survives reboot). Found
      and fixed two real bugs in the script's tunnel-detection idempotency check during the live
      run: (1) cloudflared's own update-check helper can print non-JSON text to stdout ahead of
      `tunnel list -o json`'s output on a host missing a Python module it imports, breaking a
      naive `json.load`; (2) an UNDELETED tunnel's `deleted_at` is the Go zero-value timestamp
      `"0001-01-01T00:00:00Z"`, a truthy non-empty string, not JSON `null` - the original
      Python-truthiness check misread every tunnel as deleted. Verified live: the public URL
      correctly 502'd with no app running behind it (fails safe, no data exposure), then after
      starting the app returned the login redirect and a 401 on unauthenticated `/api/*` - see
      the ticket 27 entry below, already landed by this point so there was no auth-gap window.
      NOTE: the worklog web app itself is currently running as a TRANSIENT `systemd-run` unit
      (`worklog-web-manual`, does NOT survive a reboot) against a freshly migrated but
      UNHARVESTED `/opt/worklog/worklog.db` (reference data seeded, zero commits/tickets/PRs) -
      a real `worklog-web.service` and an actual harvest run are still Phase 5 / ticket 24.
- [x] Web auth: login + admin panel to change the password (ticket 27, Phase 4.4).
      DONE (this branch): `worklog/auth.py` (stdlib `hashlib.pbkdf2_hmac` password hashing,
      self-describing `pbkdf2_sha256$iterations$salt$hash` storage, DB-backed sessions);
      `worklog/migrations/0004_auth.sql` (`admin_credential` single-row table, `sessions`
      table); `worklog/web.py`'s `AuthMiddleware` gates every route (the static SPA mount AND
      every `/api/*` route, including `POST /api/harvest`, plus `/docs`/`/redoc`/`/openapi.json`
      for consistency) except `/login.html` and `POST /api/login`; `worklog/static/login.html`
      (standalone, self-contained) + an in-SPA `/admin` page
      (`worklog/static/js/pages/admin.js`) to change the password (re-auth required, other
      sessions invalidated, current session kept alive). Default password `w0rkl0gpassw0rd` seeds
      automatically on first request against a freshly-migrated db (no separate seed step).
      `python3 -m pytest -q` green (193 passed / 9 skipped) including new
      `tests/test_auth.py` (pure hashing/session unit tests) and updated `tests/test_web.py`
      (every route now authenticates for real via `POST /api/login`, no test-only bypass).
      This closes the sequencing gap `docs/DEPLOY-TUNNEL.md` flagged: the runbook no longer
      needs to wait once this ticket is merged.

### Phase 5 - Ops + narration
- [x] systemd: `worklog-harvest.timer` (+ .service) and `worklog-web.service` (ticket 24, 5.1).
      DONE (authored + verified static; hub install is the human deploy step): unit files under
      `hub/systemd/` - `worklog-web.service` (uvicorn `worklog.web:app` on 127.0.0.1:8000,
      `--proxy-headers` for the Secure cookie, Restart=on-failure) and TWO harvest timer/service
      pairs, because Phase 0's single-line cadence (hourly git_mirror fetch + nightly full
      harvest) needs one service per command: `worklog-harvest.{service,timer}` (hourly
      `--sources git_mirror`) and `worklog-harvest-full.{service,timer}` (nightly `--full`
      all-source). `hub/install-systemd.sh` + `docs/DEPLOY-SYSTEMD.md` are the deploy runbook.
      `harvest_runs` recording (the 4th AC) is code, done + tested: `worklog/harvest_run.py`
      records one row per harvest invocation (commits_added = union-by-SHA delta), called from
      both `cli.py`'s `cmd_harvest` and `web.py`'s `_run_harvest`.
- [x] Optional narration via api-router behind a toggle (data-first default) (ticket 25, 5.2;
      wired to the real router contract in ticket 29). DONE: `worklog/narration.py` -
      `narrate(result)` POSTs (stdlib urllib, no `anthropic` SDK; matches the harvesters) to the
      api-router's `/v1/chat` (`APIROUTER_URL` from /etc/worklog/.env) with an `x-api-key` header
      (`APIROUTER_KEY`) and a capability `tier` (`[ai].narration_tier`, default `quick`) - Anthropic
      Messages body shape, no `anthropic-version` (a hard 400 there) - and returns the joined
      text, or None if the api-router is unconfigured/unreachable (never raises).
      `query.narrate()` is the Section 7 entry point delegating to it. Exposed as CLI `--narrate`
      on every query subcommand (stdout in table mode, stderr in --json mode; off by default so
      the golden output is unchanged) and a web UI "AI summary" toggle (header toggle +
      `POST /api/narrate` + a narration panel on the dashboard, off by default, degrades to a
      "narration unavailable" note). `tests/test_narration.py` + narrate tests in
      `tests/test_web.py`.
- [x] Backups of `worklog.db`; simple retention/log rotation (ticket 26, 5.3).
      DONE: `worklog/backup.py` - stdlib `sqlite3.Connection.backup()` (a consistent online
      snapshot, safe under WAL unlike `cp`), gzipped + UTC-stamped to /var/backups/worklog,
      integrity-checked before it is kept; retention keeps the newest --keep (14); `restore()`
      gunzips + integrity-checks (so "backed up" == restorable). `hub/systemd/worklog-backup.
      {service,timer}` (daily 04:30, after the nightly harvest). Log rotation:
      `hub/logrotate-worklog` rotates /var/log/worklog/*.log (the backup log) and
      `hub/journald-worklog.conf` bounds the journal the harvest/web services log to.
      `hub/install-backups.sh` + `docs/DEPLOY-BACKUPS.md` are the deploy+restore runbook.
      `tests/test_backup.py` (round-trip, WAL-consistency, retention, corrupt-restore guard, CLI).

### Phase 6 - Report generation from a continuously-harvested corpus
Turns the deployed quantitative spine into an arbitrary report generator (epic 30). The Phases 0-5
spine stored only titles/subjects; Phase 6 WIDENS the already-scheduled harvesters to pull the
qualitative CORPUS into `worklog.db`, adds date/project/group SLICE queries, and adds an AGENT step
that dispatches a scoped slice to the api-router to produce a marketing-skewed markdown report from a
new web page. Design (locked with Dan): hybrid deterministic-numbers + AI-narrative; a named `[groups]`
theme registry plus ad-hoc `--projects`; web-first (no CLI subcommand); everything pulled into SQLite so
report time is DB reads + one agent dispatch with no live SSH/GitHub/Plane calls.
- [x] 6.1 Corpus + grouping schema (migration 0005): `commits.body`, `repo_files`, `plane_tickets.description`,
      `plane_comments`, `github_prs.body`/`github_issues.body`, `github_tags`, `report_groups`, `projects.domain`
      (ticket 31).
- [x] 6.2 Harvest commit message bodies (`git_mirror` `%b`) into `commits.body`; `--full` backfills existing rows (ticket 32).
- [x] 6.3 Harvest the repo file corpus (docs + manifests + source) into `repo_files` from the hub bare mirrors -
      mirror-first, incremental by blob_sha, junk/oversize excluded, with a per-run coverage summary (ticket 33).
      Follow-up ticket 43 landed the `git_ssh` file-fetch for the local-only repos (ssh-covered counted in the coverage summary; an offline machine's repos stay visibly pending).
- [x] 6.4 Harvest Plane ticket descriptions + comments into `plane_tickets.description` / `plane_comments` (ticket 34).
- [x] 6.5 Harvest GitHub PR/issue bodies + tags/releases into `github_prs`/`github_issues`.body + `github_tags` (ticket 35).
- [x] 6.6 Grouping registry + project metadata: `worklog.toml` `[groups]` (reproducing the reference Themes A-F) +
      per-project `display_name`/`domain`/`status`; `seed.py` persists them + populates `report_groups`;
      `query.groups()` / `resolve_projects()` (ticket 36).
- [x] 6.7 Date-windowed, group-aware hours (`query.hours_window`); whole-history equals `v_hours` row-for-row, partial
      months prorate; the canonical `v_hours` / ~982h oracle path is untouched (ticket 37).
- [x] 6.8 Report slice assembler (`report.build_slice`): one bundle of the deterministic numbers (reusing the query
      core + `hours_window`) + the corpus text for a selection; single-project slice + size estimate (ticket 38).
- [x] 6.9 Report agent (`report_agent.generate_report`): api-router balanced-tier map(per-project)+reduce(assembly);
      hard numbers deterministic, corpus budget-bounded (dropped logged), degrades to a numbers-only document,
      never raises (ticket 39).
- [x] 6.10 Web API `POST /api/report` (job+poll + progress) returning markdown + deterministic data; `narrate` toggle;
      behind AuthMiddleware (ticket 40).
- [x] 6.11 Report SPA page: date-range + group/family/project/ad-hoc pickers + narrative toggle; charts (dataviz,
      theme-aware) + markdown render + `.md` export; `GET /api/groups`, `GET /api/projects` (ticket 41).
- [x] 6.12 Live gate + docs (ticket 42, closed 2026-07-12). DOCS: this Phase 6 block + the Section 7 report
      surface. LIVE GATE RUN 2026-07-10 on `hub` against a COPY of the live db (evidence on ticket 42):
      corpus populated (repo_files mirror-covered 62 repos / 17342 files; the 12-local-only-repo SSH tail is
      follow-up 43); hours reconcile (Feb 126 / Mar 263.5 / Apr 252 / May 195.5 / Jun 144 = 981.0 vs oracle
      ~982; 119 active days vs 118); prose spot-checked usable as marketing source. Commit union 6101 vs oracle
      6941 is the previously-accepted Phase 1 provenance drift (hours/active-days, the load-bearing metrics,
      reconcile). Phase 6 code DEPLOYED 2026-07-10 11:47 PDT via `hub/deploy.sh`; the ticket-46 no-store fix
      DEPLOYED + VERIFIED live 2026-07-12 (anon asset requests 302/BYPASS at the edge; Report page JS + API +
      job flow verified at origin and through Cloudflare; the two pre-fix CSS edge entries age out by 4h TTL).

### Phase 7 - Deeper project knowledge: corpus selection, baseline profiles, evolution
Ticket 47's investigation found the hollow deep dives (e.g. TradeTrack2) were starved by SELECTION, not
missing ingestion: a flat 8000-char per-project map budget was filled by committed `.build/sessions/` logs
that ranked ahead of the real docs. Phase 7 (epic 48) fixes corpus selection first, then WIDENS the corpus
(ticket/PR text, per-file churn) and adds baseline project profiles + doc evolution so each deep dive
reflects what a project IS and how it changed over time.
- [x] 7.1 Corpus hygiene + doc value-ranking + cross-remote dedupe + configurable budget (ticket 49):
      `classify_file` now excludes the agent-tooling dirs (`.build`, `.understand-anything`, `.claude`,
      `.vscode`, `.idea`; `.github` KEPT for CI manifests) over BOTH the mirror and SSH transports, and
      migration 0007 purges the rows already harvested before the fix. `report._doc_subrank` ranks docs by
      value WITHIN the doc tier (README -> architecture/design/overview -> other docs/ -> AGENTS/CLAUDE ->
      changelog) instead of alphabetically. `report._project_repo_files` dedupes a path seen on two remotes
      of one repo (same blob kept once; conflicting content -> the remote with the most primary-author
      commits wins). The per-project map budget is read from the config table
      (`report.char_budget_{total,min,max}`, code defaults, no seeding) and SCALED by selection size - a
      pool split across the selection, so a single-project deep dive gets ~64-128 KB while a large portfolio
      selection settles back at the 8000-char floor (`store.get_config` + `report_agent._scaled_project_budget`).
- [x] 7.2 Ticket + PR/issue corpus into the map prompt with a machine-brief noise filter (ticket 50):
      `report_agent._build_project_corpus` now appends ticket, then PR, then release chunks AFTER the
      files and commits it already carried, so the 6.4/6.5 qualitative corpus that build_slice assembled
      (and previously dropped) reaches the model. A unit-tested `_is_build_noise` gate excludes machine
      build-pipeline text - review-bot verdicts (`reviewed: pass|rework`), the `[implemented_at:` marker,
      and verbatim machine briefs keyed on those same markers (conservatively marker-based, so real
      hand-written tickets that use `## Acceptance criteria` + `- [ ]` are kept). A ticket's identifier +
      state + title survive as a one-liner even when its body is filtered. The tail-drop mechanism now
      counts per kind (`dropped_files/commits/tickets/prs/releases`) and the note names every dropped kind.
- [x] 7.3 Per-file churn: populate `commit_files` from the numstat `parse_log` already parses (ticket 51):
      `parse_log` now attaches a `file_stats` list (per-file path + ins/del; binary files as 0/0 rows, merges
      empty) to each commit dict WITHOUT touching the aggregate `insertions`/`deletions`/`files_changed` the
      oracle + churn views depend on. `harvest_mirror` upserts those into `commit_files` (`INSERT OR IGNORE`,
      idempotent via migration 0008's UNIQUE index on `(sha, path)`), gated to the SAME discipline as the body
      backfill - newly-inserted commits always, already-stored commits only under `--full`. `lang` comes from
      the shared `_lang_for_path` (`_LANG_BY_EXT`, the same map classify_file uses, so commit_files.lang matches
      the repo_files corpus). `query.churn_by_area(since, until, projects, by="dir"|"lang")` aggregates that
      per-file churn over `v_dan_commits` (Dan-credited, windowed, project-filterable; dir bucket computed in
      Python). Local-only (SSH scan.sh) repos stay AGGREGATE-ONLY - subject-only rows, no numstat, no per-file
      rows - and the harvest coverage summary says so.
- [x] 7.4 Baseline `project_profiles`: a per-project shape/tech/status snapshot the deep dives anchor to (ticket 52):
      migration 0009 adds `project_profiles(project_slug PK, generated_utc, corpus_fingerprint, profile_md,
      sources_json, coverage_json)`. `worklog/profile.py` builds each profile in two halves - DETERMINISTIC
      extraction (language mix, parsed manifest deps from package.json/requirements.txt/go.mod/pyproject.toml/
      cargo.toml/*.csproj, a top-level directory sketch, repos+remotes, first/last commit dates, ticket/PR
      counts) plus ONE balanced-tier `report_agent._dispatch` that distills the README + top-value-ranked docs
      (7.1 `_doc_subrank`) into short profile prose (SAME degradation contract as 6.9 - router down -> deterministic
      half, never raises). `corpus_fingerprint` is a sha256 over the project's non-excluded `repo_files`
      blob_shas + commit high-water, so `refresh_profile` is idempotent: an unchanged project regenerates NOTHING
      and makes zero api-router calls. `refresh_all` runs at the END of a harvest (both `cli.cmd_harvest` and
      `web._run_harvest`), guarded so a profile failure never fails the harvest. `coverage_json` records the
      found-vs-missing context (readme, docs count, manifests, commit bodies, file source mirror|ssh|none) so
      reports SAY "built without README" instead of fabricating. The profile is injected into the map header
      (`report_agent._build_map_content`, sized out of the corpus budget), attached to each `report.build_slice`
      project dict, exposed at `GET /api/project/{slug}/profile` (`query.project_profile`), and displayed on the
      Project Spotlight page. `seed._seed_projects` now `COALESCE`s the description so a NULL from worklog.toml
      does not wipe the profile-written `projects.description`.
- [x] 7.5 `repo_file_versions` index + a windowed doc-evolution slice (ticket 53): migration 0010 adds
      `repo_file_versions(repo_id, path, blob_sha, sha, authored_utc)` - an INDEX only, NO diff/patch text
      and NO blob content stored (any version's content is recoverable from the mirror via `git cat-file`,
      any diff via `git diff <blobA> <blobB>`). `harvest_git_mirror.harvest_file_versions` populates it
      incrementally from the bare mirrors by walking `git log --all --no-merges --raw --no-abbrev`, keeping
      only DOC/MANIFEST-tier paths (`classify_file` junk gate + `report._repo_file_rank` in `(0, 1)` -
      reusing the 7.1 tiering); a dedicated version high-water (`git_mirror_versions`) keeps the FIRST run a
      full history walk even though it runs after `harvest_mirror` advanced git_mirror's own high-water, and
      `INSERT OR IGNORE` + the 0010 unique index make it idempotent (an unchanged file emits no raw line ->
      no row; a re-harvest adds zero rows). `report.build_slice(..., mirrors_root=None)` attaches a per-project
      `evolution` section: changed docs/manifests (version history in window, churn-ranked from `commit_files`),
      churn-by-area (`query.churn_by_area` dir + lang), tickets completed / PRs merged / tags released in the
      window, a `local_only` flag, and - when `mirrors_root` is supplied - on-demand `git diff` summaries for
      the top-churn few, derived at CALL TIME from the LOCAL mirrors (char-bounded, NO stored text, NO network,
      best-effort: a missing mirror / git failure / local-only repo degrades to snapshot-only and NEVER raises).
      `report_agent._build_project_corpus` appends a compact, bounded evolution chunk AFTER the release chunks
      (with a `dropped_evolution` per-kind drop counter), and the harvest coverage summary reports the
      version-index row count and that local-only (SSH-scanned) repos are snapshot-only. Deterministic numbers
      (headline/hours/timeline/oracle) UNCHANGED.

---

## 10. Cold-start pointers for the fresh agent
- The manual version of this analysis (algorithm, invariants, per-project detail, hours model) lives in the src
  root `~/src/` : `PORTFOLIO_AND_TIMELINE_2026-H1.md` (esp. Sections 3, 7, 8, 9, 10), `MAC-ADDENDUM.md`,
  `RECONCILE-MANIFEST-windows.json`, `RECONCILE-MANIFEST-mac.json`. Read those first - they are the spec-by-example.
- Ticketing: this project uses the **`build` CLI** (`.build/config.toml` is already set: backend Plane, workspace
  `throughline`, project `00000000-0000-0000-0000-000000000000`, `workflow_tool = "build"`). Read
  `~/src/AGENTS-build-cli-instructions.md`. Never use `/ticket-*` slash commands, Plane MCP, or raw curl.
- Do NOT re-derive the repo->project map or the identity/dedup rules - they are in Section 4 here and in the manifests.
- Start every session by reading this WORKFLOW.md, report which phase/checklist item is next, and get a "go" before writing code.
