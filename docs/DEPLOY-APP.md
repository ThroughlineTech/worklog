# Deploy an app-code update to the hub - runbook

Use [`hub/deploy.sh`](../hub/deploy.sh) to refresh the `worklog/` app on the always-on
`worklog-hub` LXC. It calls [`hub/deploy-remote.sh`](../hub/deploy-remote.sh) for the on-hub
swap, restart, and health check. This is the normal app deployment path; first-time systemd
installation is covered in [`DEPLOY-SYSTEMD.md`](DEPLOY-SYSTEMD.md).

An explicit request to deploy authorizes the agent to stage, verify, and perform the swap.
Do not ask for deployment permission again after that authorization.

| Setting | Live value |
| --- | --- |
| Proxmox SSH target | `root@pve2.throughlinetech.net` |
| Container ID / hostname | `111` / `worklog-hub` |
| App directory | `/opt/worklog/app` |
| Non-secret runtime config | `/etc/worklog/worklog.toml` |
| Public URL | `https://worklog.throughlinetech.net` |

## Why a dedicated script (not just re-run install-systemd.sh)

`hub/install-systemd.sh` is safe to re-run, but `systemctl enable --now` is a **no-op on an
already-running service** - so after an `rsync` of new code it never restarts `worklog-web` and
the new code is never picked up. `hub/deploy.sh` does the missing piece: atomic app-dir swap
(with a timestamped backup), `pip install`, migrate+seed, **restart**, health-check, and
**automatic rollback** if the restarted service does not answer.

## What it does

`hub/deploy.sh [git-ref]` (default `HEAD`), run from a dev machine with the repo + SSH access:

1. `git archive` the ref (committed files only - no `.git`, no working-tree cruft).
2. Ship the tarball + `deploy-remote.sh` into CT 111 on `pve2.throughlinetech.net`, via
   `ssh $PVE pct exec`.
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

Before a full tree deployment, inspect and reconcile differences between the live app and
the selected git ref. The AI tier rollout preserved installation-specific server code that
was already present on the hub; a full tree swap can replace those changes.

```sh
# Stage the committed ref; live db, app directory, and service remain untouched:
STAGE_ONLY=1 hub/deploy.sh HEAD

# Deploy that same committed ref after verification:
hub/deploy.sh HEAD

# Defaults can be overridden with environment variables:
#   PVE=root@pve2.throughlinetech.net   VMID=111   KEEP_BACKUPS=3
```

`STAGE_ONLY=1` still updates pip and dependencies in the shared `/opt/worklog/venv`;
it is not a fully isolated dry run. Pin both invocations to the same commit SHA if `HEAD`
could change between staging and deployment. The app archive contains committed files,
while the deploy driver copies `hub/deploy-remote.sh` from the local working tree.

## Runtime configuration and AI tiers

The canonical runtime configuration is `/etc/worklog/worklog.toml`. Preserve its machine,
author, project, and other installation settings when updating it; do not replace it with
`worklog.toml.example`. Keep a timestamped backup before changing configuration. Check for a
`WORKLOG_CONFIG` override or an app-local `/opt/worklog/app/worklog.toml`, because either can
take precedence over the canonical file. Reconcile any active app-local configuration into
the canonical file before a full tree deployment, which excludes ignored runtime files.

The `[ai]` table selects `generation_tier` (default `balanced`) and `narration_tier` (default
`quick`); supported values are `quick`, `balanced`, and `smart`. The api-router owns the
tier-to-model mapping. Worklog validates and captures these settings at web/CLI startup.
Restart `worklog-web.service` after changing them; future CLI and harvest processes load
the new values at startup. Connection credentials remain in the hub-only secret file.

> Migration note (ticket 45): `deploy-remote.sh` step 4 (`python -m worklog.init_db`) is what
> applies new migrations - the web app itself never migrates on connect. Report runs against a
> not-yet-migrated db degrade gracefully (e.g. pre-0006 = report cache silently off), so a
> skipped step 4 costs performance, not correctness.

## After the deploy: refresh the corpus (Phase 6)

The swap migrates the schema but does **not** populate the new Phase 6 corpus
(`commits.body`, `repo_files`, Plane descriptions/comments, GitHub bodies/tags). When deploying
a corpus change, kick one full harvest or wait for the nightly `worklog-harvest-full.timer`.
An AI tier/configuration change does not require a harvest.

```sh
ssh root@pve2.throughlinetech.net 'pct exec 111 -- systemctl start worklog-harvest-full.service'
ssh root@pve2.throughlinetech.net 'pct exec 111 -- journalctl -fu worklog-harvest-full.service'
```

## Verify

```sh
ssh root@pve2.throughlinetech.net 'pct exec 111 -- systemctl status worklog-web.service --no-pager'
ssh root@pve2.throughlinetech.net 'pct exec 111 -- curl -I http://127.0.0.1:8000/'
# Expect HTTP 302 to the login page (or 200), then open https://worklog.throughlinetech.net.
```

Inspect the deployed configuration and startup settings to verify a tier change without
making a paid generation request.

## Cloudflare edge cache (ticket 46)

Since ticket 46 the app stamps `Cache-Control: no-store` on every response (see
`worklog/web.py`'s AuthMiddleware), so Cloudflare never edge-caches app assets and a deploy
is visible on the very next page load - no purge, no hard refresh.

Deploying code from BEFORE that fix - or the first deploy OF the fix itself - still needs a
**one-time manual purge**, because the stale `.js`/`.css` entries already at the edge were
cached under the old headers (4h TTL) and the edge will not revalidate them on its own:
Cloudflare dashboard -> zone `throughlinetech.net` -> Caching -> Purge Everything. A browser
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
If deployment changed runtime configuration, restore its recorded backup separately before
restarting. Verify the service and loopback HTTP response again after rollback.
