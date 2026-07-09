#!/bin/bash
# setup-cloudflare-tunnel.sh - Phase 4 / ticket 22 (4.3): publish the worklog web UI at
# worklog.example.com via a Cloudflare Tunnel, matching how Plane and claude-intercom
# are already published (docs/WORKFLOW.md Section 1, Section 9 Phase 0 decisions block).
#
# Record of the REAL commands Dan runs on hub as root, kept in the repo so the tunnel
# setup is reproducible and reviewable - same pattern as hub/provision-hub.sh. Idempotent where
# reasonably possible (existence checks before create/move); the apt + systemd steps are
# re-runnable. Runs INSIDE the LXC as root, AFTER Phase 4's FastAPI app + static SPA are in
# place and reachable locally (see worklog/web.py main(), default 127.0.0.1:8000).
#
# STOP - READ THIS FIRST: ticket 27 (Phase 4.4, web login + admin panel) gates whether it is
# SAFE to run this script for real. Until ticket 27 lands, running this script publishes the
# entire dataset (git history, Plane tickets) to the internet with no login. See
# docs/DEPLOY-TUNNEL.md for the full sequencing/auth-gap warning and the Cloudflare Access
# stopgap option - do not run this against the real hub without reading that doc first.
#
# cloudflared tunnel login (step 3) is INHERENTLY INTERACTIVE - it prints a URL that must be
# opened in a browser to authorize the hub against Dan's Cloudflare account. It cannot be
# scripted end-to-end; this script pauses and waits for it.
set -euo pipefail

TUNNEL_NAME="worklog"
HOSTNAME_FQDN="worklog.example.com"
SECRETS_DIR="/etc/worklog/cloudflared"
CONFIG_DST="$SECRETS_DIR/config.yml"
CERT_DST="$SECRETS_DIR/cert.pem"

echo "=== 1. Install cloudflared (Cloudflare apt repo + package) ==="
export DEBIAN_FRONTEND=noninteractive
if ! command -v cloudflared >/dev/null 2>&1; then
  mkdir -p --mode=0755 /usr/share/keyrings
  curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg
  echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' \
    > /etc/apt/sources.list.d/cloudflared.list
  apt-get update -qq
  apt-get install -y -qq cloudflared >/dev/null
  echo "cloudflared installed: $(cloudflared --version)"
else
  echo "cloudflared already installed: $(cloudflared --version)"
fi

echo "=== 2. Create the cloudflared secrets directory (never committed; same convention as /etc/worklog/.env) ==="
mkdir -p "$SECRETS_DIR"
chmod 700 "$SECRETS_DIR"
echo "$SECRETS_DIR ready (0700)"

echo "=== 3. Authenticate cloudflared to Dan's Cloudflare account (INTERACTIVE - MANUAL) ==="
# 'cloudflared tunnel login' opens (or prints, over SSH) a URL Dan must open in a real browser
# and approve the example.com zone for. There is no non-interactive equivalent - Dan
# must run this step himself, in person, watching the terminal. Re-running when a cert already
# exists is harmless (Cloudflare just re-issues), so this is safe to re-run if unsure.
if [ -f "$CERT_DST" ]; then
  echo "cert already installed at $CERT_DST - skipping login"
else
  echo "Run this yourself now if the script has not already paused on it:"
  echo "  cloudflared tunnel login"
  cloudflared tunnel login
  # Default output path is \$HOME/.cloudflared/cert.pem (i.e. /root/.cloudflared/cert.pem as
  # root). Move it under the shared secrets convention rather than leaving it in root's home.
  if [ -f "$HOME/.cloudflared/cert.pem" ]; then
    mv "$HOME/.cloudflared/cert.pem" "$CERT_DST"
    chmod 600 "$CERT_DST"
    echo "moved cert.pem to $CERT_DST"
  else
    echo "ERROR: cloudflared tunnel login did not produce \$HOME/.cloudflared/cert.pem - check output above." >&2
    exit 1
  fi
fi
# Every cloudflared invocation below needs to find the cert we just relocated.
export TUNNEL_ORIGIN_CERT="$CERT_DST"

echo "=== 4. Create the named tunnel '$TUNNEL_NAME' (skips if it already exists) ==="
tunnel_uuid_for_name() {
  # cloudflared tunnel list -o json -> [{"id": "...", "name": "...", "deleted_at": "...", ...}, ...]
  # Two real bugs found live on hub (ticket 22 deploy), both fixed below:
  # (1) cloudflared's own update-check helper can print unrelated text (e.g. a Python traceback,
  #     on a host whose system python3 lacks a module that helper imports) to STDOUT ahead of the
  #     JSON, which breaks a naive json.load(sys.stdin). raw_decode() from the first '[' sidesteps
  #     this by parsing only the JSON array itself, ignoring any leading/trailing noise.
  # (2) An UNDELETED tunnel's "deleted_at" is NOT JSON null - it is the Go zero-value timestamp
  #     "0001-01-01T00:00:00Z", a non-empty (truthy) string. `not t.get("deleted_at")` therefore
  #     misread EVERY tunnel, deleted or not, as deleted, so this function never matched anything
  #     and the script always fell through to (failing) tunnel creation. Compare explicitly
  #     against the zero-value prefix instead of relying on Python truthiness.
  cloudflared tunnel list -o json 2>/dev/null | python3 -c '
import json, sys
name = sys.argv[1]
raw = sys.stdin.read()
start = raw.find("[")
if start == -1:
    sys.exit(0)
try:
    data, _ = json.JSONDecoder().raw_decode(raw[start:])
except ValueError:
    sys.exit(0)
for t in data:
    deleted_at = t.get("deleted_at") or ""
    is_deleted = bool(deleted_at) and not deleted_at.startswith("0001-01-01")
    if t.get("name") == name and not is_deleted:
        print(t["id"])
        break
' "$1"
}

TUNNEL_UUID="$(tunnel_uuid_for_name "$TUNNEL_NAME")"
if [ -n "$TUNNEL_UUID" ]; then
  echo "tunnel '$TUNNEL_NAME' already exists: $TUNNEL_UUID"
else
  cloudflared tunnel create "$TUNNEL_NAME"
  TUNNEL_UUID="$(tunnel_uuid_for_name "$TUNNEL_NAME")"
  echo "created tunnel '$TUNNEL_NAME': $TUNNEL_UUID"
fi
if [ -z "$TUNNEL_UUID" ]; then
  echo "ERROR: could not resolve a tunnel id for '$TUNNEL_NAME' after create." >&2
  exit 1
fi

echo "=== 5. Move the tunnel credentials file under the secrets convention ==="
# 'cloudflared tunnel create' writes <uuid>.json next to cert.pem (same default directory,
# i.e. \$HOME/.cloudflared as root) UNLESS it is already there. This file is the tunnel's
# private credential - never committed, referenced by path only from config.yml (step 6).
CRED_NAME="${TUNNEL_UUID}.json"
CRED_DST="$SECRETS_DIR/$CRED_NAME"
if [ -f "$CRED_DST" ]; then
  echo "credentials already at $CRED_DST"
elif [ -f "$HOME/.cloudflared/$CRED_NAME" ]; then
  mv "$HOME/.cloudflared/$CRED_NAME" "$CRED_DST"
  chmod 600 "$CRED_DST"
  echo "moved credentials to $CRED_DST"
else
  echo "ERROR: could not find $CRED_NAME in $HOME/.cloudflared or $SECRETS_DIR - check step 4's output." >&2
  exit 1
fi

echo "=== 6. Install the non-secret config (from this repo's hub/cloudflared-config.yml) ==="
# This step assumes hub/cloudflared-config.yml from this repo checkout has already been copied
# onto the hub, e.g.:
#   scp hub/cloudflared-config.yml root@hub.example.lan:/etc/worklog/cloudflared/config.yml
# (see docs/DEPLOY-TUNNEL.md for the exact copyable sequence). Once present, substitute the
# real tunnel id for the <TUNNEL_ID> placeholder.
if [ -f "$CONFIG_DST" ]; then
  sed -i "s/<TUNNEL_ID>/$TUNNEL_UUID/g" "$CONFIG_DST"
  chmod 600 "$CONFIG_DST"
  echo "config installed at $CONFIG_DST (tunnel id substituted: $TUNNEL_UUID)"
else
  echo "MANUAL STEP: copy hub/cloudflared-config.yml to $CONFIG_DST, replace <TUNNEL_ID> with"
  echo "  $TUNNEL_UUID"
  echo "then chmod 600 $CONFIG_DST, and re-run this script (steps 1-5 are idempotent and will skip)."
  exit 1
fi

echo "=== 7. Create the DNS route ($HOSTNAME_FQDN -> tunnel $TUNNEL_NAME) ==="
# Safe to re-run: if the route already points at this tunnel, cloudflared no-ops; if it points
# elsewhere, it errors rather than silently stealing the record (delete the old route first if
# that is genuinely what's wanted - see docs/DEPLOY-TUNNEL.md rollback section).
cloudflared tunnel route dns "$TUNNEL_NAME" "$HOSTNAME_FQDN"

echo "=== 8. Install cloudflared as a persistent systemd service (restarts on boot/failure) ==="
# --config here (not just what's in $CONFIG_DST) matters: cloudflared's own default lookup is
# \$HOME/.cloudflared/config.yml, which resolves to /root/.cloudflared/... even under sudo and
# would NOT find our file under /etc/worklog/cloudflared. Baking --config into the installed
# unit sidesteps that. This is cloudflared's own installer (not a hand-written unit file) -
# consistent with provision-hub.sh's preference for vendor-provided setup over a bespoke unit.
# NOTE: this is cloudflared's OWN service only. worklog-web.service / worklog-harvest.timer
# (the app + harvester) are Phase 5 / ticket 24 territory, not this script.
if systemctl is-enabled cloudflared >/dev/null 2>&1; then
  echo "cloudflared service already installed - restarting to pick up any config changes"
  systemctl restart cloudflared
else
  cloudflared --config "$CONFIG_DST" service install
  systemctl enable --now cloudflared
fi
echo "cloudflared service status:"
systemctl --no-pager status cloudflared || true

echo "=== 9. Verify ==="
echo "tunnel info:"
cloudflared tunnel info "$TUNNEL_NAME" || true
echo "local app check (should be the FastAPI/SPA app the tunnel proxies to):"
curl -sS -o /dev/null -w "  127.0.0.1:8000 -> HTTP %{http_code}\n" http://127.0.0.1:8000/ || \
  echo "  WARNING: nothing answering on 127.0.0.1:8000 yet - start the worklog web app before" \
       "expecting worklog.example.com to serve real content (Phase 5 / ticket 24 makes" \
       "this a systemd service too; until then run it by hand: python -m worklog.web --db ...)."
echo "External DNS/edge check (may take a few minutes to propagate): from ANY machine, run"
echo "  curl -I https://$HOSTNAME_FQDN"
echo "See docs/DEPLOY-TUNNEL.md for the full verification + rollback steps."
echo "=== DONE ==="
