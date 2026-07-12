"""git_ssh harvester (Section 3.2) - SUPPLEMENT + provenance.

For each dev machine the hub runs `ssh <target> '<bash> -s -- <src_root> <since>' < scan.sh`,
parses the control-char stream scan.sh emits, and:
  - upserts commits NOT already in the mirrors (unpushed / local-only) by SHA,
  - records commit_machines(sha, machine) provenance for EVERY sha seen on that machine, and
  - fetches the text-file corpus of LOCAL-ONLY repos (repo_id local:<root>, no hub bare
    mirror) into repo_files (ticket 43), reusing harvest_git_mirror.classify_file for
    include/exclude/size-cap parity and store.upsert_repo_file for identical rows;
    incremental by blob_sha so unchanged files are never re-fetched or rewritten.

Every SSH call uses `-i KEY -o BatchMode=yes -o ConnectTimeout=15` so an offline machine
fails fast and is skipped (caught next run), never hanging the harvest. On a successful
contact machines.online_last_utc / last_harvest_utc are stamped.

The transport (default_ssh_runner) is injectable so the parse/upsert/provenance logic AND
the file-fetch are tested without a network; the real multi-machine run is hub work.
"""

from __future__ import annotations

import argparse
import base64
import os
import subprocess
import sys
from pathlib import Path

from . import config as configmod
from . import db as dbmod
from . import harvest_git_mirror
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


def _remote_cmd(machine, *args) -> str:
    """Build the remote command string: '<bash> -s -- "<arg>" ...' (script rides on stdin).

    Uses the machine's remote_bash (dev-windows needs the full Git-Bash path because its default
    SSH shell is cmd.exe); quotes it when it contains spaces. Used for the scan.sh pass
    (args = src_root, since) and the ticket-43 file-fetch scripts (args = repo path).
    """
    bash = machine.get("remote_bash") or "bash"
    if " " in bash:
        bash = f'"{bash}"'
    quoted = " ".join(f'"{a}"' for a in args)
    return f"{bash} -s -- {quoted}"


# ----------------------------------------------------- local-only file-fetch (ticket 43)
#
# Repos WITH a remote are covered by the hub bare mirrors (6.3 snapshot_repo_files); repos
# that key to local:<root> have no mirror, so their text files are fetched here, over the
# SAME injectable runner (and therefore the same BatchMode + ConnectTimeout contract).
# Two round trips per repo: `ls-tree -r -l -z HEAD` (the exact listing shape the mirror
# path parses), then ONE `cat-file --batch` fed only the CHANGED blob shas. The batch
# output is length-delimited binary, so the remote pipes it through base64 to survive the
# runner's text-mode decode byte-for-byte.

# Remote script for the tree listing; $1 = the repo's absolute path on the dev machine.
_LS_TREE_SCRIPT = 'git -C "$1" ls-tree -r -l -z HEAD\n'


def _cat_batch_script(blob_shas) -> str:
    """The stdin script for the single cat-file --batch round trip; $1 = repo path.

    `bash -s` consumes stdin for the script itself, so the changed blob shas ride INSIDE
    the script as a quoted heredoc instead of on cat-file's stdin. Shas are de-duplicated
    (two paths can share one blob) preserving order.
    """
    shas = "\n".join(dict.fromkeys(blob_shas))
    # pipefail: without it a git that dies mid-stream still exits 0 through base64 and a
    # TRUNCATED blob would be stored under its full blob_sha (the incremental check would
    # then never repair it). Belt: rc!=0 aborts; braces: the per-blob size guard below.
    return ("set -o pipefail\n"
            "git -C \"$1\" cat-file --batch <<'WORKLOG_SHAS' | base64\n"
            f"{shas}\nWORKLOG_SHAS\n")


def parse_cat_file_batch(data: bytes) -> dict[str, bytes]:
    """Parse `git cat-file --batch` output bytes into {blob_sha: raw_content_bytes}.

    Each record is '<sha> blob <size>\\n' followed by exactly <size> content bytes and a
    terminating LF; a bad sha emits '<sha> missing\\n' with no content. Content is length-
    delimited (it may contain newlines and any byte), so records are walked by byte count.
    """
    blobs: dict[str, bytes] = {}
    i = 0
    while i < len(data):
        nl = data.find(b"\n", i)
        if nl < 0:
            break
        fields = data[i:nl].decode("ascii", "replace").split()
        i = nl + 1
        if len(fields) == 3 and fields[1] == "blob":
            try:
                size = int(fields[2])
            except ValueError:
                break
            blobs[fields[0]] = data[i:i + size]
            i += size + 1  # skip the content bytes + the record-terminating LF
        # '<sha> missing' (or any other non-blob header) carries no content payload
    return blobs


def fetch_repo_files(conn, machine, key, repo_id, repo_path, runner=default_ssh_runner,
                     run_utc=None) -> dict:
    """Fetch one local-only repo's text files over SSH into repo_files (ticket 43).

    Same include/exclude/size-cap rules as the mirror snapshot (classify_file), identical
    rows (store.upsert_repo_file), incremental by blob_sha: an unchanged (repo_id, path,
    blob_sha) is never re-fetched or rewritten, and when NOTHING changed the cat-file round
    trip is skipped entirely. Returns {repo_id, covered, files_stored, files_unchanged,
    error}; never raises on a failed remote command (covered stays False -> repo stays in
    the pending tail).
    """
    run_utc = run_utc or dbmod._utc_now()
    stats = {"repo_id": repo_id, "covered": False, "files_stored": 0,
             "files_unchanged": 0, "error": None}

    rc, out, err = runner(machine["ssh_target"], key, _remote_cmd(machine, repo_path),
                          _LS_TREE_SCRIPT)
    if rc != 0:
        stats["error"] = (err or "").strip()[:200] or f"ls-tree rc={rc}"
        return stats

    prev = dict(conn.execute(
        "SELECT path, blob_sha FROM repo_files WHERE repo_id=?", (repo_id,)))
    wanted = []  # (blob_sha, size, path, is_doc, lang) for files whose blob changed
    for blob_sha, size, fpath in harvest_git_mirror.parse_ls_tree(out):
        include, is_doc, lang = harvest_git_mirror.classify_file(fpath, size)
        if not include:
            continue
        if prev.get(fpath) == blob_sha:
            stats["files_unchanged"] += 1
            continue
        wanted.append((blob_sha, size, fpath, is_doc, lang))
    if not wanted:
        stats["covered"] = True
        return stats

    rc, out, err = runner(machine["ssh_target"], key, _remote_cmd(machine, repo_path),
                          _cat_batch_script([w[0] for w in wanted]))
    if rc != 0:
        stats["error"] = (err or "").strip()[:200] or f"cat-file rc={rc}"
        return stats
    try:
        blobs = parse_cat_file_batch(base64.b64decode(out))
    except ValueError as e:  # binascii.Error is a ValueError
        stats["error"] = f"base64 decode failed: {e}"[:200]
        return stats

    for blob_sha, size, fpath, is_doc, lang in wanted:
        raw = blobs.get(blob_sha)
        if raw is None or b"\x00" in raw:  # missing or contains NUL -> binary, skip
            continue
        if len(raw) != size:  # truncated transfer; skip so the next run retries this blob
            continue
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:  # not valid UTF-8 text -> binary, skip
            continue
        store.upsert_repo_file(conn, repo_id, fpath, blob_sha, size, lang, content,
                               is_doc, run_utc)
        stats["files_stored"] += 1
    stats["covered"] = True
    return stats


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
                "file_repos": 0, "files_stored": 0, "files_unchanged": 0,
                "error": (err or "").strip()[:200]}

    added = seen = 0
    local_repos: dict[str, str] = {}  # relpath -> local:<root> repo_id (ticket 43 targets)
    for r in parse_scan(out):
        utc, local, date_local = timeutil.normalize(r["authored_iso"], tz_name)
        if since and date_local < since:
            continue
        if until and date_local > until:
            continue
        repo_id = store.upsert_repo(conn, r["remote"] or None, root_commit=r["root"] or None,
                                    rel_path=r["relpath"] or None, meta=meta)
        if repo_id.startswith("local:"):
            local_repos[r["relpath"]] = repo_id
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

    # ticket 43: fetch the local-only repos' text files while this machine's paths are in
    # hand (nothing else persists a repo's filesystem path per machine). Excluded repos are
    # never snapshotted (parity with snapshot_repo_files); per-repo isolation so one bad
    # repo cannot kill the machine's harvest (or roll back its commits).
    file_repos = files_stored = files_unchanged = 0
    for relpath in sorted(local_repos):
        repo_id = local_repos[relpath]
        row = conn.execute("SELECT is_excluded FROM repos WHERE repo_id=?",
                           (repo_id,)).fetchone()
        if row and row[0]:
            continue
        repo_path = f"{src_root.rstrip('/')}/{relpath}" if relpath else src_root
        try:
            st = fetch_repo_files(conn, machine, key, repo_id, repo_path,
                                  runner=runner, run_utc=now_utc)
        except Exception as e:  # noqa: BLE001 - per-repo isolation
            st = {"covered": False, "error": f"{type(e).__name__}: {e}"[:200]}
        if st.get("covered"):
            file_repos += 1
            files_stored += st.get("files_stored", 0)
            files_unchanged += st.get("files_unchanged", 0)
        else:  # repo stays in the pending tail (count_pending_local_repos) for the next run
            print(f"git_ssh: SKIP file-fetch {relpath or '.'} on {name}: {st.get('error')}",
                  file=sys.stderr)

    conn.execute(
        "UPDATE machines SET online_last_utc=?, last_harvest_utc=? WHERE name=?",
        (now_utc, now_utc, name))
    return {"machine": name, "contacted": True, "added": added, "seen": seen,
            "file_repos": file_repos, "files_stored": files_stored,
            "files_unchanged": files_unchanged, "error": None}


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

def _print_ssh_coverage(conn, results) -> None:
    """The git_ssh side of the repo_files coverage summary (ticket 43).

    Same style as harvest_git_mirror._print_coverage_summary: one ssh-covered line
    (repos whose files were fetched/verified this run + offline machines skipped), plus
    the SHARED pending count - a local-only repo whose machine was offline or whose fetch
    failed stays visibly pending for the next run, never silently dropped.
    """
    covered = sum(r.get("file_repos", 0) for r in results)
    stored = sum(r.get("files_stored", 0) for r in results)
    unchanged = sum(r.get("files_unchanged", 0) for r in results)
    offline = sum(1 for r in results if not r.get("contacted"))
    print(f"repo_files: ssh-covered {covered} repos ({stored} files stored, "
          f"{unchanged} unchanged), skipped {offline} offline machines")
    pending = harvest_git_mirror.count_pending_local_repos(conn)
    if pending:
        print(f"repo_files: SSH file-fetch pending for {pending} local-only repos "
              f"(machine offline or fetch failed; retried next run)")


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
    _print_ssh_coverage(conn, results)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
