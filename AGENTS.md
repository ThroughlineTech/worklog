# AGENTS.md - Worklog (Throughline Worklog)

Read this before you touch anything. It is the agent-agnostic contract for working
in this repo: any coding agent (Claude Code, Codex, Gemini, Copilot, a `build` CLI
worker, etc.) is expected to follow it. It captures the working expectations that are
NOT obvious from the code alone. Generic agent conventions (commits, notifications,
the `build` CLI for tickets, the ASCII rule) live in the universal `~/src/AGENTS.md`;
the full product spec is `docs/WORKFLOW.md` - that file is the SOURCE OF TRUTH, do not
invent scope beyond it.

## Who you are

You are building **Worklog** (display name **Throughline Worklog**): a self-hosted
service that harvests git history (GitHub mirrors + SSH-scan of dev machines), Plane
tickets, and GitHub PRs/issues into one SQLite dataset and answers timeline/project
questions through a web UI and a CLI. Single repo. Plane project: **`throughline`**
(`00000000-0000-0000-0000-000000000000`); tickets are bare numbers (confirm via
`build list`). All ticket ops go through the `build` CLI (see
`~/src/AGENTS-build-cli-instructions.md`) - no direct REST, no Plane MCP, no
`/ticket-*` commands.

## The deployment (the "hub")

The product runs on an always-on **Proxmox LXC** on the cluster, NOT on a dev machine.

| thing | value |
| --- | --- |
| Proxmox node / CT | `pve`, VMID `100`, unprivileged Debian 13 (`hub/provision-hub.sh`) |
| hostname / LAN IP | `hub` / `192.168.1.10` (DHCP, `vmbr0`) |
| stack | python3 3.13 + sqlite3 + a venv at `/opt/worklog/venv` (uvicorn/FastAPI) |
| secrets | `/etc/worklog/.env` (0600, root, NEVER committed) |
| non-secret config | `/etc/worklog/worklog.toml` (versioned template is `./worklog.toml.example`) |
| dev machines it harvests | dev-mac, dev-windows-2, dev-windows (see `worklog.toml.example [[machines]]`) |

The hub reaches every dev machine read-only over SSH with a dedicated key
(`/root/.ssh/worklog_ed25519`). Dev machines run only `sshd` + `git`; the hub carries
all deps and secrets. **Machine identity is moving to Tailscale** (stable across DHCP /
Wi-Fi); the web UI is published over a **Cloudflare Tunnel at
`worklog.example.com`** (decided 2026-07-08), which requires a login + a
minimal admin panel to change the password (default `w0rkl0gpassw0rd` until changed).

## Project specifics

- **Language/stack:** Python 3 (stdlib-first) for harvesters, store, query core, and
  the FastAPI web API; SQLite for the store; a build-free vanilla-JS SPA for the
  frontend (use the `dataviz` skill for every chart; theme-aware light/dark). Keep the
  harvester in Python even if the frontend uses a build step.
- **Dedup by commit SHA is the core invariant.** The same repos are cloned on several
  machines; a SHA is identical across clones, so a machine is *provenance*, not a
  multiplier. Union by SHA. Repo identity = normalized remote URL; `local:<root_commit>`
  fallback. The Loomwork-forked marketing sites SHARE root commit `e2bd729f696b` - never
  key a repo by root alone; remote URL wins.
- **Author identity** (Section 4.2 / `worklog.toml.example [authors]`): credit only Dan's emails;
  keep Alex Collaborator (collaborator) separate; drop the fork-upstream authors and the
  excluded repos. Do NOT re-derive the identity or repo->project map - it is seed data.
- **Harvesters are idempotent + incremental:** `INSERT OR IGNORE` by SHA, per-(repo,
  source) high-water marks, `--full` to force a rescan. Every SSH call uses
  `-i "$WORKLOG_SSH_KEY" -o BatchMode=yes -o ConnectTimeout=15` so an offline machine
  fails fast and is skipped, never hangs the harvest.
- **One query core** shared by the CLI and the web API - do not implement queries twice.
  Normalize timestamps to UTC and to `America/Los_Angeles` so day-buckets are meaningful.
- **Never hardcode secrets.** Read the Plane token / GitHub PAT / SSH key path from
  `/etc/worklog/.env` on the hub, not from source. The versioned
  `worklog.toml.example` template documents non-secret registries/mappings.
- **ASCII only** in everything you write (Windows + Git Bash + curl mangle non-ASCII on a
  round-trip, which has broken Plane updates before).

## Conductor inputs

Values the `run-backlog` conductor (`~/src/AGENTS-run-backlog-instructions.md`, driven by
`/run-backlog`) reads for THIS repo.

- **Ticket prefix / grouping:** bare numbers (confirm via `build list`). Backlog is grouped
  by **Phase epics** (Phase 0-5: tickets 1, 7, 13, 19, 23 are the epics; children are
  numbered `N.x`). A SCOPE that names a phase/epic means: do its unfinished children in
  ascending ticket-number order, then STOP. Never pull a ticket out of Backlog/Planning
  unless it is named in SCOPE.
- **Branch prefix:** `worklog-<slug>` (never commit to main). The Phase 0 setup used
  `phase0-hub-access`.
- **Gates** (run for real, paste verbatim output). The stack is Python and lands over the
  phases, so gates are stack-appropriate and the `.build/config.toml [review.checks]` is
  intentionally blank until code exists:
  - Python source: `python3 -m pytest -q` (unit tests + the Section 8 oracle regression
    once Phase 1 lands) and a syntax/import check (`python3 -m py_compile <changed>` or
    `ruff check` if adopted).
  - INFRA tickets (Phase 0: LXC, SSH, secrets) have no code gate - verify FUNCTIONALLY:
    container boots + deps on PATH; `ssh <machine> 'git --version'` non-interactive from
    the hub; `/etc/worklog/.env` is 0600 and git-ignored; `worklog.toml` parses (tomllib).
- **Source roots** (read, do not guess): `docs/WORKFLOW.md` (the spec / source of truth,
  esp. Sections 4, 5, 8); `worklog.toml.example` (machines, github, authors, dedup, repo->project
  map); `hub/` (hub provisioning). As code lands it will live under a `worklog/` package
  (harvesters/store/query core) + web assets. Spec-by-example in `~/src/`:
  `PORTFOLIO_AND_TIMELINE_2026-H1.md` (Sections 3,7,8,9,10), `MAC-ADDENDUM.md`,
  `RECONCILE-MANIFEST-windows.json`, `RECONCILE-MANIFEST-mac.json`.
- **Review invariants** the reviewer must enforce where relevant:
  - **Dedup by SHA:** union by SHA; a machine is provenance, not a multiplier. Repo
    identity is remote-URL-first with `local:<root>` fallback; the Loomwork shared root
    `e2bd729f696b` is resolved by remote URL, never by root alone.
  - **Identity:** credit only Dan's emails; Alex/collaborator kept separate; fork-upstream
    authors + excluded repos dropped. Seed data is not re-derived.
  - **Acceptance oracle (Section 8):** Phase 1 must reproduce union **6,941** commits /
    **118** active days / **~982h**; adding dev-windows-2 must NOT increase the totals.
  - **Idempotent/incremental harvest:** `INSERT OR IGNORE` by SHA; offline machines skipped
    via `BatchMode` + `ConnectTimeout`, never hang.
  - **Secrets:** only in `/etc/worklog/.env` (0600, never committed); no token/PAT/key in
    source; `worklog.toml.example` stays non-secret.
  - **One shared query core** (CLI == web); timestamps normalized to UTC + local tz.
- **Deploy / irreversible (never inside the loop):** the hub is real infrastructure. These
  are manual + explicit, done only on an explicit go: creating/altering the LXC; authorizing
  the hub SSH key on a dev machine; placing/rotating secrets; joining Tailscale; setting up
  the Cloudflare Tunnel + `worklog.example.com` DNS; installing systemd timers;
  deploying/restarting the web service. Building and testing is one thing; shipping to the
  always-on hub is a separate step you wait for Dan to authorize.
