# Deploy the Cloudflare Tunnel (Phase 4 / ticket 22, 4.3) - runbook

HUMAN-ASSISTED. This is a copy-paste runbook for Dan (or whoever has hub access) to run BY HAND
against the real hub LXC. It is not something an agent should execute - creating the
tunnel, touching DNS, and installing a systemd service on the hub are irreversible-ish
infrastructure changes. The versioned artifacts this runbook drives are
[`hub/setup-cloudflare-tunnel.sh`](../hub/setup-cloudflare-tunnel.sh) (the scripted parts) and
[`hub/cloudflared-config.yml`](../hub/cloudflared-config.yml) (the non-secret routing config).

---

## STOP - read this before running anything: the auth gap

**Ticket 27 (Phase 4.4: web login + admin panel) has NOT landed yet as of this ticket (22).**
The Context Note on ticket 22 says the tunnel "pairs with the new web-auth ticket... since the
UI is internet-facing," and the acceptance criteria require "no public unauthenticated exposure
of the dataset beyond the chosen tunnel."

**If you run this runbook before ticket 27 lands, `worklog.example.com` serves the
entire dataset - full git commit history, Plane tickets - to anyone on the internet who finds
or guesses the URL, with no login of any kind.** That is a real exposure, not a theoretical one:
once the DNS route + tunnel are live, the app has no auth layer of its own to stop it.

Pick one (this is your call, not something to default silently):

- **(a) Wait.** Hold off running this runbook until ticket 27 has landed on this branch (or
  merged to main) and the web app's login is actually enforced in front of every route,
  including the static SPA and `/api/*`. This is the simplest option if the tunnel isn't
  urgently needed yet.
- **(b) Stand up the tunnel now, gate it with Cloudflare Access as a stopgap.** If you want the
  tunnel infrastructure ready before ticket 27 lands, add a **Cloudflare Access** policy (part
  of Cloudflare Zero Trust, free for small teams) in front of the `worklog.example.com`
  hostname: Zero Trust dashboard -> Access -> Applications -> Add an application -> Self-hosted,
  set the hostname, and add a policy that allows only your email via one-time-PIN (OTP) login.
  This puts Cloudflare's own login page in front of the tunnel before any request reaches
  uvicorn, closing the gap until the app's own auth (ticket 27) lands. Remove or loosen the
  Access policy once ticket 27's login is confirmed working end-to-end, if you'd rather rely on
  the app's own auth going forward.

Do not skip this decision. The rest of this runbook works the same either way - Cloudflare
Access is configured in the dashboard, not in `hub/setup-cloudflare-tunnel.sh` or
`hub/cloudflared-config.yml`, so it layers on top without changing anything below.

---

## Prerequisites

- SSH access to `hub` as root (Tailscale `100.101.102.10` or LAN `192.168.1.10`; see
  `worklog.toml [hub]`).
- A Cloudflare account with the `example.com` zone already added (the same account/zone
  Plane and claude-intercom are published under).
- The worklog web app buildable/runnable on the hub far enough to answer on `127.0.0.1:8000`
  (Phase 4 tickets 20/21). Phase 5 (ticket 24) will turn this into `worklog-web.service`; until
  then, run it by hand for testing: `python -m worklog.web --db /path/to/worklog.db` from the
  hub's venv (`/opt/worklog/venv/bin/python -m worklog.web ...`).
- This repo checked out somewhere you can `scp` from (your dev machine, or a hub checkout if one
  exists by the time you run this - Phase 5 owns deciding how the hub gets the app's code).

## Command sequence

Run these in order. Steps that call into `hub/setup-cloudflare-tunnel.sh` are idempotent-ish
(safe to re-run; already-done steps are skipped) - the script itself has the authoritative
comments for what each step does and why.

```sh
# 1. From your dev machine: copy this repo's tunnel artifacts to the hub.
scp hub/setup-cloudflare-tunnel.sh root@hub.example.lan:/root/setup-cloudflare-tunnel.sh
scp hub/cloudflared-config.yml     root@hub.example.lan:/etc/worklog/cloudflared/config.yml
# (the second scp will fail with "No such file or directory" the very first time, since
# /etc/worklog/cloudflared/ doesn't exist yet - that's fine, the script creates it in step 2
# below; just re-run this scp line after the script's first pass, or run:
#   ssh root@hub.example.lan 'mkdir -p /etc/worklog/cloudflared'
# first if you'd rather not re-run it.)

# 2. SSH to the hub and run the script.
ssh root@hub.example.lan
chmod +x /root/setup-cloudflare-tunnel.sh
/root/setup-cloudflare-tunnel.sh
# This walks through, in order: install cloudflared -> create the secrets dir ->
# 'cloudflared tunnel login' (INTERACTIVE - see below) -> create the 'worklog' tunnel ->
# relocate its credentials under /etc/worklog/cloudflared/ -> install config.yml with the real
# tunnel id substituted -> create the DNS route -> install + start the cloudflared systemd
# service -> print a verification summary.
```

**Step 3 inside the script (`cloudflared tunnel login`) is interactive and cannot be scripted
end-to-end.** It prints a URL; open it in any browser, log into the Cloudflare account that owns
`example.com`, and authorize. The script waits for this to complete before continuing.

If the second `scp` in step 1 failed (secrets dir didn't exist yet), re-run it now that the
script has created `/etc/worklog/cloudflared/`, then re-run `/root/setup-cloudflare-tunnel.sh` -
steps 1-5 will detect they're already done and skip straight to installing the config (step 6)
and the remaining steps.

## Verify success

```sh
# On the hub: cloudflared is running and healthy
systemctl status cloudflared

# On the hub: the app is actually listening locally (the tunnel has nothing to proxy to
# otherwise) - Phase 5 will make this a systemd service; until then it's whatever you started
# by hand per the prerequisites above.
curl -I http://127.0.0.1:8000/

# From ANY machine (does not need to be on the tailnet or LAN - that's the point of the tunnel):
curl -I https://worklog.example.com
# Now that ticket 27's login gate has landed, expect a 302 to /login.html (any unauthenticated
# GET of a non-API path is redirected there - see worklog/web.py's AuthMiddleware), or a 401 for
# a GET of an /api/* path. NOT a bare 200 - an anonymous 200 here would mean the auth gate is
# not actually in front of the tunnel. This should arrive within a few minutes of the DNS route
# being created - Cloudflare DNS/edge propagation is usually fast but not instant.

# Confirm the session cookie is actually marked Secure once traffic comes in over HTTPS (the
# cookie's Secure flag is derived from request.url.scheme - see worklog/web.py's "Cookie flags"
# judgment call - which depends on uvicorn honoring cloudflared's X-Forwarded-Proto header):
curl -i -X POST https://worklog.example.com/api/login \
  -H 'content-type: application/json' -d '{"password":"<the current admin password>"}' \
  | grep -i 'set-cookie:.*worklog_session'
# Expect "Secure" in that Set-Cookie line. If it's missing, uvicorn is not seeing/trusting
# X-Forwarded-Proto - re-check its proxy_headers/forwarded_allow_ips settings before relying on
# this over the public tunnel.
```

If `curl -I https://worklog.example.com` times out or returns a Cloudflare error page
(5xx / "1033: Argo Tunnel error"): check `systemctl status cloudflared` on the hub first (tunnel
down or misconfigured), then confirm the app is actually listening on `127.0.0.1:8000`.

## Roll back

If something is wrong and you want the hostname to stop resolving to the hub:

```sh
# On the hub: stop and disable cloudflared so it doesn't restart on reboot.
systemctl stop cloudflared
systemctl disable cloudflared

# Delete the DNS route (removes the CNAME cloudflared created for the hostname).
# cloudflared has no CLI subcommand to remove a DNS route once created ('tunnel route dns' only
# adds one) - do this in the Cloudflare dashboard instead:
#   dash.cloudflare.com -> example.com -> DNS -> Records -> find the
#   worklog.example.com CNAME (points at <tunnel-id>.cfargotunnel.com) -> Delete.

# Fully uninstall the systemd service (optional, if you want cloudflared gone entirely):
cloudflared service uninstall

# To remove the tunnel itself (optional - only if you're abandoning this setup, not just
# pausing it):
cloudflared tunnel cleanup worklog   # closes any lingering connections
cloudflared tunnel delete worklog
```

Rolling back does not touch the worklog app itself (uvicorn/FastAPI keep running on
`127.0.0.1:8000` if they were already running) or any data in `worklog.db` - this only affects
public reachability.
