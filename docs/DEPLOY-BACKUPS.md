# Deploy Worklog backups + retention + log rotation (Phase 5 / ticket 26, 5.3) - runbook

HUMAN-ASSISTED. Installing the backup timer and touching journald/logrotate on the always-on
`hub` LXC is infrastructure (the "Conductor inputs" list installing systemd timers as a
never-in-the-loop step), so an agent authors + verifies the artifacts and stops here; a human
runs the install. Versioned artifacts:

- [`worklog/backup.py`](../worklog/backup.py) - the stdlib online backup + retention + restore.
- [`hub/systemd/worklog-backup.{service,timer}`](../hub/systemd/) - the daily schedule.
- [`hub/logrotate-worklog`](../hub/logrotate-worklog) - rotates `/var/log/worklog/*.log`.
- [`hub/journald-worklog.conf`](../hub/journald-worklog.conf) - bounds the journal (the harvest +
  web services log there).
- [`hub/install-backups.sh`](../hub/install-backups.sh) - the scripted install.

## What it does

| Piece | Behavior |
| --- | --- |
| Backup | `sqlite3.Connection.backup()` (a consistent online snapshot, safe under WAL - a plain `cp` of a live db can be torn), gzipped + UTC-stamped to `/var/backups/worklog/worklog-<stamp>.db.gz`. Every snapshot is `PRAGMA integrity_check`'d before it is kept. |
| Schedule | `worklog-backup.timer` daily at 04:30 local (after the 03:00 nightly full harvest, so each backup includes that night's harvest). Persistent, so a missed run catches up once after downtime. |
| Retention | keep the newest **14** backups (`--keep 14`); the UTC-stamped names sort chronologically, so retention is "delete all but the newest N". |
| Restore | `python -m worklog.backup --db <db> --restore <file.db.gz>` gunzips the backup over the db and integrity-checks the result. |
| Harvester log rotation | The harvest/web services log to the **journal**; `journald-worklog.conf` caps it (SystemMaxUse=300M, MaxRetentionSec=90day). The backup service's file log (`/var/log/worklog/backup.log`) is rotated by **logrotate** (weekly, keep 8, compressed, `copytruncate`). |

## Prerequisites

- `hub/provision-hub.sh` (venv) and `hub/install-systemd.sh` (ticket 24: the app + code checkout
  at `/opt/worklog/app`, the migrated `/opt/worklog/worklog.db`) already run.
- SSH to `hub` as root.

## Command sequence

```sh
# From your dev machine, if the repo isn't already synced to the hub (ticket 24 does this):
rsync -a --delete --exclude .git --exclude '*.db' ./ root@hub.example.lan:/opt/worklog/app/

# On the hub:
ssh root@hub.example.lan
/opt/worklog/app/hub/install-backups.sh
```

The installer makes `/var/backups/worklog` + `/var/log/worklog`, installs+enables the backup
timer, installs the logrotate config (and validates it with `logrotate --debug`), installs the
journald drop-in and restarts `systemd-journald`, then takes one backup immediately so you can
see it work.

## Verify

```sh
systemctl list-timers 'worklog-backup*'         # next run scheduled
systemctl start worklog-backup.service          # run one now
ls -lh /var/backups/worklog                     # worklog-<stamp>.db.gz files, newest last
cat /var/log/worklog/backup.log                 # "backup: ... ; retained N (keep=14)"

# Prove a backup is restorable (into a scratch path, not the live db):
/opt/worklog/venv/bin/python -m worklog.backup \
  --db /tmp/restore-check.db \
  --restore "$(ls -1 /var/backups/worklog/worklog-*.db.gz | tail -1)"
sqlite3 /tmp/restore-check.db 'PRAGMA integrity_check; SELECT COUNT(*) FROM commits;'
rm -f /tmp/restore-check.db

# journald bound is active:
journalctl --disk-usage
```

## Restore for real (disaster recovery)

```sh
# 1. Stop anything writing the db.
systemctl stop worklog-web.service worklog-harvest.timer worklog-harvest-full.timer

# 2. Restore the chosen backup over the live db (keep a copy of the current file first).
cp /opt/worklog/worklog.db /opt/worklog/worklog.db.pre-restore 2>/dev/null || true
/opt/worklog/venv/bin/python -m worklog.backup \
  --db /opt/worklog/worklog.db \
  --restore /var/backups/worklog/worklog-<stamp>.db.gz

# 3. Bring services back.
systemctl start worklog-web.service worklog-harvest.timer worklog-harvest-full.timer
```

`restore` refuses (raises) if the restored file fails its integrity check, so a corrupt backup
never silently replaces a good db.

## Roll back the install

```sh
systemctl disable --now worklog-backup.timer
rm -f /etc/systemd/system/worklog-backup.service /etc/systemd/system/worklog-backup.timer
rm -f /etc/logrotate.d/worklog /etc/systemd/journald.conf.d/worklog.conf
systemctl daemon-reload && systemctl restart systemd-journald
```

Existing backups under `/var/backups/worklog` are left untouched.
