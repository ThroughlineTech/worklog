#!/bin/bash
# install-systemd.sh - Phase 5 / ticket 24 (5.1): install the Worklog systemd units on the hub.
#
# Record of the REAL commands run on hub as root to turn the hand-started, does-not-
# survive-reboot setup (the transient worklog-web-manual unit ticket 22 left behind) into
# enabled, restart-on-failure services + scheduled harvest timers. Same pattern as
# hub/provision-hub.sh and hub/setup-cloudflare-tunnel.sh: idempotent-ish, re-runnable, runs
# INSIDE the LXC as root. See docs/DEPLOY-SYSTEMD.md for the full runbook + verification.
#
# Assumed hub layout (created/verified below):
#   APP_DIR   /opt/worklog/app     this repo checked out here (contains the worklog/ package)
#   VENV      /opt/worklog/venv    provisioned by hub/provision-hub.sh
#   DB        /opt/worklog/worklog.db
#   MIRRORS   /var/lib/worklog/mirrors   bare mirrors for git_mirror (--mirrors-root default)
#   /etc/worklog/.env    hub-only secrets (0600, root) - NOT touched here
set -euo pipefail

APP_DIR="/opt/worklog/app"
VENV="/opt/worklog/venv"
DB="/opt/worklog/worklog.db"
MIRRORS="/var/lib/worklog/mirrors"
UNIT_SRC="$(cd "$(dirname "$0")/systemd" && pwd)"
UNIT_DST="/etc/systemd/system"

echo "=== 1. Preconditions ==="
if [ ! -d "$APP_DIR/worklog" ]; then
  echo "ERROR: $APP_DIR/worklog not found. Check this repo out to $APP_DIR first, e.g.:" >&2
  echo "  git clone <this-repo> $APP_DIR   (or rsync/scp your working copy there)" >&2
  exit 1
fi
if [ ! -x "$VENV/bin/python" ]; then
  echo "ERROR: $VENV/bin/python missing. Run hub/provision-hub.sh first." >&2
  exit 1
fi
if [ ! -f /etc/worklog/.env ]; then
  echo "ERROR: /etc/worklog/.env missing (needed for GITHUB_TOKEN / SSH key / Plane token)." >&2
  exit 1
fi
if [ ! -f /etc/worklog/worklog.toml ]; then
  echo "ERROR: /etc/worklog/worklog.toml missing (copy and adapt worklog.toml.example)." >&2
  exit 1
fi

echo "=== 2. Python deps into the venv (fastapi+uvicorn; provision only installed uvicorn) ==="
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

echo "=== 3. Runtime dirs ==="
mkdir -p "$MIRRORS"
echo "mirrors dir: $MIRRORS"

echo "=== 4. Migrate + seed the db (idempotent; web auth needs the schema present) ==="
( cd "$APP_DIR" && "$VENV/bin/python" -m worklog.init_db \
    "$DB" --toml /etc/worklog/worklog.toml )

echo "=== 5. Install unit files ==="
for u in worklog-web.service \
         worklog-harvest.service worklog-harvest.timer \
         worklog-harvest-full.service worklog-harvest-full.timer; do
  install -m 0644 "$UNIT_SRC/$u" "$UNIT_DST/$u"
  echo "installed $UNIT_DST/$u"
done
systemctl daemon-reload

echo "=== 6. Enable + start ==="
# The web app is a long-running service (enable --now starts it and on boot). The harvest
# TIMERS are what get enabled (not the oneshot services themselves) - enabling a timer is what
# schedules its service.
systemctl enable --now worklog-web.service
systemctl enable --now worklog-harvest.timer
systemctl enable --now worklog-harvest-full.timer

echo "=== 7. Status ==="
systemctl --no-pager status worklog-web.service || true
systemctl --no-pager list-timers 'worklog-*' || true
echo "local app check:"
curl -sS -o /dev/null -w "  127.0.0.1:8000 -> HTTP %{http_code}\n" http://127.0.0.1:8000/ || \
  echo "  WARNING: nothing answering on 127.0.0.1:8000 yet - check journalctl -u worklog-web"
echo "=== DONE ==="
echo "Kick a first harvest by hand (optional; timers will also fire it):"
echo "  systemctl start worklog-harvest-full.service && journalctl -fu worklog-harvest-full"
