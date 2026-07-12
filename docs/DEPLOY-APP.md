# Deploy an app-code update to the hub - runbook

Refreshing the `worklog/` app code on the always-on `hub` LXC (a code deploy, as
opposed to the first-time systemd install in [`DEPLOY-SYSTEMD.md`](DEPLOY-SYSTEMD.md)) is a
never-in-the-loop step (docs/WORKFLOW.md "Conductor inputs"): an agent stages + verifies, a
human runs the swap. The versioned artifacts are [`hub/deploy.sh`](../hub/deploy.sh) (dev-side
shipper) and [`hub/deploy-remote.sh`](../hub/deploy-remote.sh) (the on-hub swap+restart+rollback).

## Why a dedicated script (not just re-run install-systemd.sh)

`hub/install-systemd.sh` is safe to re-run, but `systemctl enable --now` is a **no-op on an
already-running service** - so after an `rsync` of new code it never restarts `worklog-web` and
the new code is never picked up. `hub/deploy.sh` does the missing piece: atomic app-dir swap
(with a timestamped backup), `pip install`, migrate+seed, **restart**, health-check, and
**automatic rollback** if the restarted service does not answer.

## What it does

`hub/deploy.sh [git-ref]` (default `HEAD`), run from a dev machine with the repo + SSH access:

1. `git archive` the ref (committed files only - no `.git`, no working-tree cruft).
2. Ship the tarball + `deploy-remote.sh` into the LXC (VMID 100 on pve, via `ssh $PVE pct exec`).
3. Run `deploy-remote.sh` in the container, which:
   - stages the tree at `/opt/worklog/app.new` (fails fast if it has no `worklog/` package),
   - `pip install -r requirements.txt` into `/opt/worklog/venv`,
   - migrates + seeds the live db (`python -m worklog.init_db`; idempotent, additive - migration
     0005 etc.),
   - atomically swaps `app.new` -> `/opt/worklog/app`, keeping `app.bak.<UTC-stamp>`,
   - `systemctl restart worklog-web`, then curls `127.0.0.1:8000/` expecting `302` (the auth gate),
   - **rolls back** to the backup and re-restarts if the health check fails (bad tree kept as
     `app.failed.<stamp>`),
   - prunes old `app.bak.*` (keeps newest `KEEP_BACKUPS`, default 3).

## Usage

```sh
# Dry run - ship + stage + pip + migrate-a-COPY only; live db, app dir, service UNTOUCHED:
STAGE_ONLY=1 hub/deploy.sh worklog-phase6-reports

# Real deploy of a branch/ref:
hub/deploy.sh worklog-phase6-reports          # or: hub/deploy.sh   (deploys HEAD)

# Knobs (env):
#   PVE=root@pve.example.com   VMID=111   KEEP_BACKUPS=3
```

> Migration note (ticket 45): `deploy-remote.sh` step 4 (`python -m worklog.init_db`) is what
> applies new migrations - the web app itself never migrates on connect. Report runs against a
> not-yet-migrated db degrade gracefully (e.g. pre-0006 = report cache silently off), so a
> skipped step 4 costs performance, not correctness.

## After the deploy: refresh the corpus (Phase 6)

The swap migrates the schema but does **not** populate the new Phase 6 corpus
(`commits.body`, `repo_files`, Plane descriptions/comments, GitHub bodies/tags). Kick one full
harvest (or wait for the nightly `worklog-harvest-full.timer`):

```sh
ssh root@pve.example.com 'pct exec 111 -- systemctl start worklog-harvest-full.service'
ssh root@pve.example.com 'pct exec 111 -- journalctl -fu worklog-harvest-full.service'
```

## Verify

```sh
ssh root@pve.example.com 'pct exec 111 -- systemctl status worklog-web.service --no-pager'
# then browse worklog.example.com -> Report page: pick a window + group, Generate.
```

## Cloudflare edge cache (ticket 46)

Since ticket 46 the app stamps `Cache-Control: no-store` on every response (see
`worklog/web.py`'s AuthMiddleware), so Cloudflare never edge-caches app assets and a deploy
is visible on the very next page load - no purge, no hard refresh.

Deploying code from BEFORE that fix - or the first deploy OF the fix itself - still needs a
**one-time manual purge**, because the stale `.js`/`.css` entries already at the edge were
cached under the old headers (4h TTL) and the edge will not revalidate them on its own:
Cloudflare dashboard -> zone `example.com` -> Caching -> Purge Everything. A browser
hard refresh does NOT do this - it only busts the browser's own cache, and the 2026-07-10
incident behind ticket 46 was exactly that gap (plus the worse half: the edge replayed an
authenticated 200 for gated assets to anonymous clients, bypassing the login gate).

## Roll back by hand (if needed later)

```sh
# In the container: swap the current app dir back to the most recent backup and restart.
cd /opt/worklog
mv app app.rollback.$(date -u +%Y%m%dT%H%M%SZ)
mv "$(ls -1dt app.bak.* | head -1)" app
systemctl restart worklog-web.service
```
This touches only the app dir + service - never `worklog.db`, the venv, or cloudflared.
