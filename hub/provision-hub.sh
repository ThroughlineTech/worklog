#!/bin/bash
# provision-hub.sh - Phase 0 / ticket 2 (0.1): stand up the hub LXC.
#
# Record of how the always-on Proxmox LXC "hub" was provisioned, kept in the
# repo so the hub is reproducible and reviewable. Idempotent-ish: safe to re-read; the
# apt/venv steps are re-runnable. Runs INSIDE the LXC as root.
#
# Container itself is created on the Proxmox node (pve) with:
#   pct create 111 local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst \
#     --hostname hub --cores 2 --memory 2048 --swap 2048 \
#     --rootfs diskImages:20 --net0 name=eth0,bridge=vmbr0,ip=dhcp,type=veth \
#     --unprivileged 1 --features nesting=1 --ostype debian --timezone host --onboot 1
#
# NOTE: step 1-2 enable a TEMPORARY root password + password SSH login at Dan's request.
# Remove /etc/ssh/sshd_config.d/99-worklog-temp.conf and rotate the password once the
# hub SSH key (ticket 3) is the working access path.
set -euo pipefail

echo "=== 1. Temporary root password (per Dan's request; to be changed) ==="
echo 'root:CHANGE_ME' | chpasswd   # actual value set out-of-band; not committed
echo "password set"

echo "=== 2. Enable temporary password SSH login (drop-in, reversible) ==="
mkdir -p /etc/ssh/sshd_config.d
cat > /etc/ssh/sshd_config.d/99-worklog-temp.conf <<'CONF'
# TEMPORARY - password login enabled at Dan's request during Phase 0 setup.
# Remove this file (and rotate the password) once key-based access is set up
# (ticket 3) and Dan has changed the password. Key auth is the permanent path.
PermitRootLogin yes
PasswordAuthentication yes
CONF
systemctl enable ssh >/dev/null 2>&1 || systemctl enable sshd >/dev/null 2>&1 || true
systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || true
echo "sshd reloaded"

echo "=== 3. Base packages ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git sqlite3 ca-certificates curl >/dev/null
echo "apt install done"

echo "=== 4. uvicorn in a dedicated venv at /opt/worklog/venv ==="
mkdir -p /opt/worklog
python3 -m venv /opt/worklog/venv
/opt/worklog/venv/bin/pip install --quiet --upgrade pip
/opt/worklog/venv/bin/pip install --quiet uvicorn
ln -sf /opt/worklog/venv/bin/uvicorn /usr/local/bin/uvicorn
echo "venv + uvicorn done"

echo "=== 5. Verify ==="
python3 --version; git --version; sqlite3 --version; /opt/worklog/venv/bin/uvicorn --version
echo "=== DONE ==="
