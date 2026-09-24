#!/bin/bash
# deploy.sh - deploy the Worklog app code to the hub FROM a dev machine.
#
# Packages the current git tree (git archive - only committed files, no .git, no
# working-tree cruft), ships it into the hub LXC, and runs
# hub/deploy-remote.sh there (atomic app-dir swap + pip + migrate + restart + rollback).
#
# Transport: worklog-hub is a Proxmox LXC (VMID 111) on pve2.throughlinetech.net,
# driven via `ssh $PVE pct exec` (the container's own sshd need not be reachable;
# the dev key is root on the Proxmox host - same
# pattern as the api-router LXC). Override PVE / VMID for a different host/container.
#
# Usage:  hub/deploy.sh [git-ref]          (default git-ref: HEAD)
#   PVE=root@pve2.throughlinetech.net        Proxmox node ssh target (default)
#   VMID=111                                hub container id (default)
#   STAGE_ONLY=1                            dry run: ship + stage + migrate-a-copy, no swap/restart
#   KEEP_BACKUPS=N                          app.bak.* dirs to retain on the hub (default 3)
#
# Run from anywhere in the repo; needs git + ssh/scp access to $PVE.
set -euo pipefail

REF="${1:-HEAD}"
PVE="${PVE:-root@pve2.throughlinetech.net}"
VMID="${VMID:-111}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE_SH="$REPO_ROOT/hub/deploy-remote.sh"
TARBALL="/tmp/worklog-deploy.$$.tar"

cd "$REPO_ROOT"
[ -f "$REMOTE_SH" ] || { echo "ERROR: $REMOTE_SH not found" >&2; exit 1; }

echo "=== 1. Package git ref '$REF' ==="
git rev-parse --verify "$REF" >/dev/null 2>&1 || { echo "ERROR: unknown git ref '$REF'" >&2; exit 1; }
git archive --format=tar -o "$TARBALL" "$REF"
echo "  $(git rev-parse --short "$REF") -> $TARBALL ($(wc -c < "$TARBALL") bytes)"

echo "=== 2. Ship into $PVE container $VMID ==="
scp -q "$TARBALL" "$PVE:/tmp/worklog-deploy.tar"
scp -q "$REMOTE_SH" "$PVE:/tmp/deploy-remote.sh"
ssh "$PVE" "pct push $VMID /tmp/worklog-deploy.tar /tmp/worklog-deploy.tar \
  && pct push $VMID /tmp/deploy-remote.sh /root/deploy-remote.sh \
  && pct exec $VMID -- chmod +x /root/deploy-remote.sh"

echo "=== 3. Run the remote deploy (STAGE_ONLY=${STAGE_ONLY:-0}) ==="
ssh "$PVE" "pct exec $VMID -- env STAGE_ONLY=${STAGE_ONLY:-0} KEEP_BACKUPS=${KEEP_BACKUPS:-3} \
  /root/deploy-remote.sh /tmp/worklog-deploy.tar"

rm -f "$TARBALL"
echo "=== deploy.sh done ==="
