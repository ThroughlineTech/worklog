#!/bin/bash
# install-backups.sh - Phase 5 / ticket 26 (5.3): install worklog.db backups + retention +
# log rotation on the hub.
#
# Idempotent-ish, re-runnable, runs INSIDE the hub LXC as root - same pattern as
# hub/install-systemd.sh (ticket 24). Installs: the daily backup timer/service, the logrotate
# config for /var/log/worklog/*.log, and the journald retention drop-in that bounds the
# harvester/web journal logs. See docs/DEPLOY-BACKUPS.md for the full runbook + restore steps.
set -euo pipefail

APP_DIR="/opt/worklog/app"
VENV="/opt/worklog/venv"
DB="/opt/worklog/worklog.db"
BACKUPS="/var/backups/worklog"
LOGDIR="/var/log/worklog"
UNIT_SRC="$(cd "$(dirname "$0")" && pwd)"
SYSTEMD_SRC="$UNIT_SRC/systemd"
UNIT_DST="/etc/systemd/system"

echo "=== 1. Preconditions ==="
if [ ! -x "$VENV/bin/python" ]; then
  echo "ERROR: $VENV/bin/python missing. Run hub/provision-hub.sh + hub/install-systemd.sh first." >&2
  exit 1
fi
if [ ! -d "$APP_DIR/worklog" ]; then
  echo "ERROR: $APP_DIR/worklog not found (check this repo out to $APP_DIR)." >&2
  exit 1
fi

echo "=== 2. Runtime dirs ==="
mkdir -p "$BACKUPS" "$LOGDIR"
echo "backups: $BACKUPS ; logs: $LOGDIR"

echo "=== 3. Backup systemd unit + timer ==="
for u in worklog-backup.service worklog-backup.timer; do
  install -m 0644 "$SYSTEMD_SRC/$u" "$UNIT_DST/$u"
  echo "installed $UNIT_DST/$u"
done
systemctl daemon-reload
systemctl enable --now worklog-backup.timer

echo "=== 4. Log rotation ==="
# 4a. logrotate for /var/log/worklog/*.log (the backup log; any future file logs).
install -m 0644 "$UNIT_SRC/logrotate-worklog" /etc/logrotate.d/worklog
echo "installed /etc/logrotate.d/worklog"
# validate the config (debug run makes no changes)
logrotate --debug /etc/logrotate.d/worklog >/dev/null && echo "logrotate config OK" || \
  echo "WARNING: logrotate --debug reported an issue - inspect /etc/logrotate.d/worklog"
# 4b. journald retention for the harvester/web journal logs.
mkdir -p /etc/systemd/journald.conf.d
install -m 0644 "$UNIT_SRC/journald-worklog.conf" /etc/systemd/journald.conf.d/worklog.conf
echo "installed /etc/systemd/journald.conf.d/worklog.conf"
systemctl restart systemd-journald
echo "journald restarted (retention bounds now active)"

echo "=== 5. Take one backup now (proves it works + seeds retention) ==="
if [ -f "$DB" ]; then
  systemctl start worklog-backup.service
  echo "recent backups:"
  ls -lh "$BACKUPS" | tail -n +1 || true
else
  echo "NOTE: $DB does not exist yet - skipping the immediate backup. The timer will run once"
  echo "  the db is created (install-systemd.sh migrates it; a harvest fills it)."
fi

echo "=== 6. Status ==="
systemctl --no-pager list-timers 'worklog-backup*' || true
echo "=== DONE ==="
echo "Restore (see docs/DEPLOY-BACKUPS.md): stop services, then"
echo "  $VENV/bin/python -m worklog.backup --db $DB --restore $BACKUPS/worklog-<stamp>.db.gz"
