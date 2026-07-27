#!/bin/bash
# deploy-remote.sh - runs INSIDE the hub LXC as root. Given a tarball of a
# fresh app tree (a `git archive` of this repo), it atomically refreshes
# /opt/worklog/app - keeping a timestamped backup - then pip-installs, migrates+seeds
# the live db, restarts worklog-web, health-checks it, and ROLLS BACK on failure.
#
# This is the piece hub/install-systemd.sh does NOT do: `systemctl enable --now` is a
# no-op on an already-running service, so re-running the installer after a code update
# never restarts worklog-web and the new code is never picked up. This script does.
#
# Invoked by hub/deploy.sh from a dev machine; can also be run by hand after staging a
# tarball into the container. Mirrors hub/install-systemd.sh conventions.
# See docs/DEPLOY-APP.md for the full runbook.
#
# Usage: deploy-remote.sh <tarball>
#   STAGE_ONLY=1    dry run: stage + pip + migrate-a-COPY only; do NOT touch the live
#                   db, app dir, or service (leaves the staged tree for inspection).
#   KEEP_BACKUPS=N  how many app.bak.* dirs to retain after a successful deploy (default 3).
set -euo pipefail

TARBALL="${1:?usage: deploy-remote.sh <tarball> (a tar of the app tree)}"
APP_DIR="/opt/worklog/app"
STAGE="/opt/worklog/app.new"
VENV="/opt/worklog/venv"
DB="/opt/worklog/worklog.db"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
KEEP_BACKUPS="${KEEP_BACKUPS:-3}"

echo "=== 1. Preconditions ==="
[ -f "$TARBALL" ] || { echo "ERROR: tarball $TARBALL not found" >&2; exit 1; }
[ -x "$VENV/bin/python" ] || { echo "ERROR: $VENV/bin/python missing (run hub/provision-hub.sh)" >&2; exit 1; }
[ -f /etc/worklog/.env ] || { echo "ERROR: /etc/worklog/.env missing (secrets)" >&2; exit 1; }
[ -f /etc/worklog/worklog.toml ] || {
  echo "ERROR: /etc/worklog/worklog.toml missing (copy and adapt worklog.toml.example)" >&2
  exit 1
}

echo "=== 2. Stage the new tree at $STAGE ==="
rm -rf "$STAGE"
mkdir -p "$STAGE"
tar -xf "$TARBALL" -C "$STAGE"
[ -d "$STAGE/worklog" ] || { echo "ERROR: staged tree has no worklog/ package - bad tarball" >&2; rm -rf "$STAGE"; exit 1; }
echo "staged $(find "$STAGE/worklog" -name '*.py' | wc -l) worklog/*.py files"

echo "=== 3. Python deps into the venv ==="
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet -r "$STAGE/requirements.txt"

echo "=== 4. Migrate + seed (idempotent, additive) ==="
if [ "${STAGE_ONLY:-0}" = "1" ]; then
  cp "$DB" /tmp/worklog-migrate-check.db
  ( cd "$STAGE" && "$VENV/bin/python" -m worklog.init_db \
      /tmp/worklog-migrate-check.db --toml /etc/worklog/worklog.toml )
  echo "=== STAGE_ONLY: migrated a COPY (/tmp/worklog-migrate-check.db); live db + app + service UNTOUCHED."
  echo "    Staged tree left at $STAGE for inspection. ==="
  exit 0
fi
( cd "$STAGE" && "$VENV/bin/python" -m worklog.init_db \
    "$DB" --toml /etc/worklog/worklog.toml )

echo "=== 5. Atomic swap (backup current -> $APP_DIR.bak.$STAMP) ==="
if [ -d "$APP_DIR" ]; then mv "$APP_DIR" "$APP_DIR.bak.$STAMP"; fi
mv "$STAGE" "$APP_DIR"

echo "=== 6. Restart worklog-web ==="
systemctl restart worklog-web.service
sleep 2

echo "=== 7. Health check (expect HTTP 302 -> /login.html, or 200) ==="
CODE="$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/ || true)"
echo "  127.0.0.1:8000 -> HTTP $CODE"
if [ "$CODE" != "302" ] && [ "$CODE" != "200" ]; then
  echo "ERROR: health check failed (HTTP $CODE). Rolling back to $APP_DIR.bak.$STAMP." >&2
  if [ -d "$APP_DIR.bak.$STAMP" ]; then
    mv "$APP_DIR" "$APP_DIR.failed.$STAMP"
    mv "$APP_DIR.bak.$STAMP" "$APP_DIR"
    systemctl restart worklog-web.service
    sleep 2
    RB="$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/ || true)"
    echo "  rolled back; 127.0.0.1:8000 -> HTTP $RB (bad tree kept at $APP_DIR.failed.$STAMP)" >&2
  fi
  exit 1
fi

echo "=== 8. Prune old backups (keep newest $KEEP_BACKUPS) ==="
ls -1dt "$APP_DIR".bak.* 2>/dev/null | tail -n "+$((KEEP_BACKUPS + 1))" | xargs -r rm -rf || true

echo "=== DONE: deployed $STAMP (backup at $APP_DIR.bak.$STAMP) ==="
echo "Corpus refresh (Phase 6) is a SEPARATE step - the new schema is migrated but not yet"
echo "populated until a full harvest runs (or wait for the nightly worklog-harvest-full.timer):"
echo "  systemctl start worklog-harvest-full.service && journalctl -fu worklog-harvest-full.service"
