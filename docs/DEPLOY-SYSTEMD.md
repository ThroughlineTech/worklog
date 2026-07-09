# Deploy the Worklog systemd units (Phase 5 / ticket 24, 5.1) - runbook

HUMAN-ASSISTED. Installing/enabling systemd units on the always-on `hub` LXC is an
irreversible-ish infrastructure step (docs/WORKFLOW.md "Conductor inputs" lists it as never-in-
the-loop), so an agent authors + statically verifies the units and stops here; a human (Dan, or
whoever holds hub access) runs the install. The versioned artifacts this runbook drives are
[`hub/systemd/`](../hub/systemd/) (the unit files) and
[`hub/install-systemd.sh`](../hub/install-systemd.sh) (the scripted install).

This is what turns the transient, does-not-survive-reboot setup ticket 22 left behind (the
`worklog-web-manual` `systemd-run` unit, plus no scheduled harvest at all) into real, enabled,
restart-on-failure services and scheduled harvest timers.

## What gets installed

| Unit | Kind | What it does |
| --- | --- | --- |
| `worklog-web.service` | long-running | uvicorn `worklog.web:app` on `127.0.0.1:8000` (what cloudflared proxies), `--proxy-headers` so the session cookie is marked Secure behind the tunnel, `Restart=on-failure` |
| `worklog-harvest.service` + `.timer` | oneshot + hourly | hourly incremental `harvest --sources git_mirror` |
| `worklog-harvest-full.service` + `.timer` | oneshot + nightly 03:00 | full `harvest --full` (git_mirror + git_ssh + plane + github) |

The two harvest pairs are how Phase 0's confirmed cadence ("hourly `git_mirror` fetch; nightly
full SSH + Plane + GitHub harvest") maps onto systemd, which needs one service per *command*, not
just per time. Every harvest run (either timer, or a manual/web trigger) records a row in
`harvest_runs` (see `worklog/harvest_run.py`).

## Assumed hub layout

`hub/install-systemd.sh` checks these and fails early with a clear message if one is missing:

- `/opt/worklog/app` - this repo checked out here (contains the `worklog/` package).
- `/opt/worklog/venv` - the venv from `hub/provision-hub.sh`. The installer runs
  `pip install -r requirements.txt` into it (provision only installed uvicorn; fastapi is
  needed too).
- `/opt/worklog/worklog.db` - the SQLite dataset (the installer migrates+seeds it via
  `python -m worklog.init_db`).
- `/var/lib/worklog/mirrors` - bare mirrors for `git_mirror` (created by the installer).
- `/etc/worklog/.env` - hub-only secrets (0600, root), read directly by the app/harvesters.

## Command sequence

```sh
# 1. From your dev machine: get this repo onto the hub at /opt/worklog/app (first time only).
#    git clone (if the hub can reach the remote) OR rsync your working copy:
rsync -a --delete --exclude .git --exclude '*.db' ./ root@hub.example.lan:/opt/worklog/app/

# 2. SSH to the hub and run the installer (idempotent; safe to re-run after a code update).
ssh root@hub.example.lan
/opt/worklog/app/hub/install-systemd.sh
```

The installer walks: preconditions -> `pip install -r requirements.txt` -> make `/var/lib/
worklog/mirrors` -> migrate+seed the db -> copy the five unit files into `/etc/systemd/system` ->
`daemon-reload` -> `enable --now` the web service and both timers -> print status.

## Verify success

```sh
# Web service up and answering locally (the tunnel has nothing to proxy otherwise):
systemctl status worklog-web.service
curl -I http://127.0.0.1:8000/          # expect 302 -> /login.html (auth gate, ticket 27)

# Timers scheduled:
systemctl list-timers 'worklog-*'       # both worklog-harvest.timer + worklog-harvest-full.timer

# Kick a full harvest by hand and watch it (optional - the nightly timer also runs this):
systemctl start worklog-harvest-full.service
journalctl -fu worklog-harvest-full.service

# Confirm the run was recorded:
sqlite3 /opt/worklog/worklog.db \
  'SELECT started_utc, sources, commits_added, notes FROM harvest_runs ORDER BY started_utc DESC LIMIT 5;'
```

After a real harvest the previously-empty `/opt/worklog/worklog.db` (ticket 22 left it migrated
but unharvested) will finally hold real commits/tickets/PRs, and the public UI at
`worklog.example.com` will serve real data behind the login.

## Roll back

```sh
systemctl disable --now worklog-web.service worklog-harvest.timer worklog-harvest-full.timer
rm -f /etc/systemd/system/worklog-web.service \
      /etc/systemd/system/worklog-harvest.service /etc/systemd/system/worklog-harvest.timer \
      /etc/systemd/system/worklog-harvest-full.service /etc/systemd/system/worklog-harvest-full.timer
systemctl daemon-reload
```

This does not touch `worklog.db`, the venv, or cloudflared - only the app/harvest units.
