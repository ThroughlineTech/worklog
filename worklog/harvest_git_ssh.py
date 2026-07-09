"""git_ssh harvester (Section 3.2) - SUPPLEMENT + provenance.

For each dev machine the hub runs `ssh <target> '<bash> -s -- <src_root> <since>' < scan.sh`,
parses the control-char stream scan.sh emits, and:
  - upserts commits NOT already in the mirrors (unpushed / local-only) by SHA, and
  - records commit_machines(sha, machine) provenance for EVERY sha seen on that machine.

Every SSH call uses `-i KEY -o BatchMode=yes -o ConnectTimeout=15` so an offline machine
fails fast and is skipped (caught next run), never hanging the harvest. On a successful
contact machines.online_last_utc / last_harvest_utc are stamped.

The transport (default_ssh_runner) is injectable so the parse/upsert/provenance logic is
tested without a network; the real multi-machine run is hub work.
"""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

from . import config as configmod
from . import db as dbmod
from . import seed as seedmod
from . import store
from . import timeutil

SOURCE = "git_ssh"
DEFAULT_SINCE = "2026-01-01"
CONNECT_TIMEOUT = 15    # seconds; offline machine fails fast (Section 3.2 / 6.1)
RUN_TIMEOUT = 300       # seconds; a whole-machine scan must not hang the harvest
US = "\x1f"
RS = "\x1e"
SCAN_SH = Path(__file__).with_name("scan.sh")

_FIELDS = ("relpath", "remote", "root", "sha", "author_email", "author_name",
           "authored_iso", "committed_iso", "subject")


# ------------------------------------------------------------------------ parse

def parse_scan(output: str) -> list[dict]:
    """Parse scan.sh's control-char stream into commit dicts (9 fields per record)."""
    out: list[dict] = []
    for record in output.split(RS):
        if not record.strip("\n"):
            continue
        parts = record.split(US)
        if len(parts) < len(_FIELDS):
            continue
        rec = dict(zip(_FIELDS, parts[: len(_FIELDS)]))
        rec["subject"] = rec["subject"].rstrip("\n")
        out.append(rec)
    return out


# --------------------------------------------------------------------- transport

def build_ssh_argv(target, key, remote_cmd, connect_timeout=CONNECT_TIMEOUT) -> list[str]:
    """The ssh argv enforcing the Section 6.1 contract (BatchMode + ConnectTimeout)."""
    cmd = ["ssh"]
    if key:
        cmd += ["-i", key]
    cmd += [
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "StrictHostKeyChecking=accept-new",
        target, remote_cmd,
    ]
    return cmd


def default_ssh_runner(target, key, remote_cmd, stdin_data,
                       connect_timeout=CONNECT_TIMEOUT, run_timeout=RUN_TIMEOUT):
    """Run one SSH command; return (returncode, stdout, stderr). Never raises on offline."""
    cmd = build_ssh_argv(target, key, remote_cmd, connect_timeout)
    # Send the script as raw LF bytes: a text-mode pipe on a Windows orchestrator would
    # translate \n -> \r\n, and the stray \r breaks POSIX `bash -s` on the remote (mac/linux).
    payload = stdin_data.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    try:
        proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=run_timeout)
        return (proc.returncode,
                proc.stdout.decode("utf-8", "replace"),
                proc.stderr.decode("utf-8", "replace"))
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {run_timeout}s"
    except OSError as e:
        return 127, "", str(e)


def _remote_cmd(machine, src_root, since) -> str:
    """Build the remote command string: '<bash> -s -- <src_root> <since>'.

    Uses the machine's remote_bash (dev-windows needs the full Git-Bash path because its default
    SSH shell is cmd.exe); quotes it when it contains spaces.
    """
    bash = machine.get("remote_bash") or "bash"
    if " " in bash:
        bash = f'"{bash}"'
    return f'{bash} -s -- "{src_root}" "{since}"'


# ---------------------------------------------------------------------- harvest

def harvest_machine(conn, machine, key, since=DEFAULT_SINCE, until=None, tz_name=None,
                    runner=default_ssh_runner, scan_text=None, meta=None,
                    now_utc=None) -> dict:
    """Contact one machine, upsert its local-only commits + provenance. Never raises on offline.

    Commits are kept when since <= authored_date_local <= until (until None = open-ended).
    """
    tz_name = tz_name or "America/Los_Angeles"
    scan_text = scan_text if scan_text is not None else SCAN_SH.read_text(encoding="utf-8")
    meta = meta if meta is not None else store.repo_meta(conn)
    name = machine["name"]
    src_root = machine.get("src_root") or ""
    now_utc = now_utc or dbmod._utc_now()

    rc, out, err = runner(machine["ssh_target"], key, _remote_cmd(machine, src_root, since),
                          scan_text)
    if rc != 0:
        return {"machine": name, "contacted": False, "added": 0, "seen": 0,
                "error": (err or "").strip()[:200]}

    added = seen = 0
    for r in parse_scan(out):
        utc, local, date_local = timeutil.normalize(r["authored_iso"], tz_name)
        if since and date_local < since:
            continue
        if until and date_local > until:
            continue
        repo_id = store.upsert_repo(conn, r["remote"] or None, root_commit=r["root"] or None,
                                    rel_path=r["relpath"] or None, meta=meta)
        cur = conn.execute(
            "INSERT OR IGNORE INTO commits(sha, repo_id, author_email, author_name, "
            "authored_utc, authored_local, authored_date_local, committed_utc, subject, "
            "is_merge) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (r["sha"], repo_id, r["author_email"], r["author_name"], utc, local, date_local,
             timeutil.normalize(r["committed_iso"], tz_name)[0] if r["committed_iso"] else None,
             r["subject"]),
        )
        added += cur.rowcount
        conn.execute("INSERT OR IGNORE INTO commit_machines(sha, machine) VALUES (?,?)",
                     (r["sha"], name))
        seen += 1

    conn.execute(
        "UPDATE machines SET online_last_utc=?, last_harvest_utc=? WHERE name=?",
        (now_utc, now_utc, name))
    return {"machine": name, "contacted": True, "added": added, "seen": seen, "error": None}


def harvest(conn, cfg, key, since=DEFAULT_SINCE, until=None, runner=default_ssh_runner,
            machines=None, now_utc=None) -> list[dict]:
    """Harvest every dev machine (role=='dev') in the registry. Returns per-machine results."""
    tz_name = configmod.local_tz(cfg)
    scan_text = SCAN_SH.read_text(encoding="utf-8")
    meta = store.repo_meta(conn)
    results = []
    for m in cfg.get("machines", []) or []:
        if m.get("role") and m["role"] != "dev":
            continue
        if machines and m["name"] not in machines:
            continue
        try:
            with conn:  # per-machine transaction; rolls back on error
                results.append(harvest_machine(conn, m, key, since=since, until=until,
                                               tz_name=tz_name, runner=runner,
                                               scan_text=scan_text, meta=meta,
                                               now_utc=now_utc))
        except Exception as e:  # one bad machine must never abort the whole harvest
            results.append({"machine": m["name"], "contacted": False, "added": 0,
                            "seen": 0, "error": f"{type(e).__name__}: {e}"[:200]})
    return results


# ------------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="git_ssh harvester (Section 3.2)")
    ap.add_argument("db_path", nargs="?", default="worklog.db")
    ap.add_argument("--since", default=DEFAULT_SINCE)
    ap.add_argument("--until", default=None, help="inclusive YYYY-MM-DD upper bound")
    ap.add_argument("--machine", action="append", default=None,
                    help="limit to named machine(s); repeatable")
    args = ap.parse_args(argv)

    cfg = configmod.load()
    key = os.environ.get("WORKLOG_SSH_KEY")  # never hardcoded; hub .env supplies it
    conn = dbmod.connect(args.db_path)
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, cfg)
    results = harvest(conn, cfg, key, since=args.since, until=args.until, machines=args.machine)
    for r in results:
        status = "ok" if r["contacted"] else f"SKIP ({r['error']})"
        print(f"{r['machine']:12} {status:32} +{r['added']} new / {r['seen']} seen")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
