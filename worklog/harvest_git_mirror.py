"""git_mirror harvester (Section 3.1) - the PRIMARY git source.

Maintains bare mirrors under <mirrors_root>/<org>/<repo>.git, parses `git log --numstat`
into commit rows, and upserts them by SHA (INSERT OR IGNORE) so re-runs add no duplicates.
Idempotent + incremental via per-(repo, source) high-water marks; --full forces a rescan.

Live GitHub discovery + clone needs a repo:read PAT (GITHUB_TOKEN, hub .env). The parse +
upsert + dedup core is exercised against real LOCAL bare repos in the tests and does not
need the network.
"""

from __future__ import annotations

import argparse
import base64
import re
import subprocess
import sys
from pathlib import Path

from . import config as configmod
from . import db as dbmod
from . import harvest_github
from . import secrets
from . import seed as seedmod
from . import store
from . import timeutil

SOURCE = "git_mirror"
DEFAULT_SINCE = "2026-01-01"
# On incremental runs the git --since lower bound is the high-water date minus this slack,
# so a commit whose committer date lags its author date (rebase/import) is still re-seen.
# Free correctness margin: INSERT OR IGNORE makes the re-scanned overlap a no-op. --full
# still forces a complete rescan regardless.
INCREMENTAL_SLACK_DAYS = 14
RS = "\x1e"   # record separator between commits
FS = "\x1f"   # field separator within a commit's header line
# %b (body-only) is LAST so the subject stays at fields[6]; the body may be multi-line and is
# emitted by git BEFORE the --numstat block, so parse_log splits it off from churn (see below).
_PRETTY = f"{RS}%H{FS}%aI{FS}%cI{FS}%ae{FS}%an{FS}%P{FS}%s{FS}%b"
# A numstat line: <ins-or-dash> TAB <del-or-dash> TAB <path>. Used to find the CONTIGUOUS
# TRAILING run of numstat lines so a multi-line commit body (emitted first) can be separated
# from the churn block that git appends last.
_NUMSTAT_RE = re.compile(r"^([0-9]+|-)\t([0-9]+|-)\t")


# --------------------------------------------------------------------------- git

def _run_git(args: list[str], cwd: str | Path | None = None, secret: str | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        shown = " ".join(_redact(args, secret))
        raise RuntimeError(f"git {shown} failed: {_redact([proc.stderr.strip()], secret)[0]}")
    return proc.stdout


# Scrub the credential out of any `http.extraheader=AUTHORIZATION: <scheme> <value>` argument,
# whatever the scheme, so neither the raw token nor its base64 form can leak into an exception or
# a log line (see _run_git). Belt-and-suspenders alongside the raw-secret replace below.
_AUTH_HEADER_RE = re.compile(
    r"(http\.extraheader=AUTHORIZATION:\s*\S+\s+)\S+", re.IGNORECASE
)


def _redact(items: list[str], secret: str | None) -> list[str]:
    out = []
    for s in items:
        if secret:
            s = s.replace(secret, "***")
        s = _AUTH_HEADER_RE.sub(r"\1***", s)
        out.append(s)
    return out


def _auth_args(token: str | None) -> list[str]:
    """One-shot `-c http.extraheader` override; never persisted to the mirror's git config.

    GitHub's git-over-HTTPS smart protocol does NOT accept a `bearer <token>` Authorization
    header - it falls through to an interactive username prompt and fails
    (`could not read Username for github.com`). The form GitHub accepts for a PAT is HTTP Basic
    with username `x-access-token` and the token as the password. The credential is base64 of
    `x-access-token:<token>`; _redact() scrubs that value from any error text regardless of the
    raw token (which never appears verbatim in the base64).
    """
    if not token:
        return []
    basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    return ["-c", f"http.extraheader=AUTHORIZATION: basic {basic}"]


def ensure_mirror(clone_url: str, mirror_dir: str | Path, full: bool = False,
                  token: str | None = None) -> Path:
    """Clone --mirror on first sight, else fetch --all --prune. Returns the mirror path.

    `token`, if given, authenticates a private HTTPS clone_url via a one-shot git config
    override (not written to the mirror's remote URL, .git/config, or any log/exception text).
    """
    mirror_dir = Path(mirror_dir)
    auth = _auth_args(token)
    if (mirror_dir / "HEAD").exists() or (mirror_dir / "packed-refs").exists() or \
            (mirror_dir.exists() and any(mirror_dir.iterdir())):
        _run_git([*auth, "fetch", "--all", "--prune"], cwd=mirror_dir, secret=token)
    else:
        mirror_dir.parent.mkdir(parents=True, exist_ok=True)
        _run_git([*auth, "clone", "--mirror", clone_url, str(mirror_dir)], secret=token)
    return mirror_dir


def _since_with_slack(hw_utc: str, days: int) -> str:
    """YYYY-MM-DD `days` before the high-water UTC timestamp (a safe --since lower bound)."""
    from datetime import datetime, timedelta

    dt = datetime.fromisoformat(hw_utc) - timedelta(days=days)
    return dt.date().isoformat()


def _root_commit(mirror_dir: str | Path) -> str | None:
    out = _run_git(["rev-list", "--max-parents=0", "--all"], cwd=mirror_dir).split()
    return sorted(out)[0] if out else None


# ----------------------------------------------------------------------- parsing

def parse_log(output: str) -> list[dict]:
    """Parse `git log --numstat --pretty=<_PRETTY>` output into commit dicts.

    _PRETTY ends in `...%s{FS}%b`, so in each RS-bounded record the header line's fields[0:7]
    are the 7 scalar fields and fields[7:] (FS-rejoined) is the FIRST physical line of the
    (possibly multi-line, possibly empty) commit body. git emits the whole body BEFORE the
    numstat block, so the body runs from that first line through every line up to the
    CONTIGUOUS TRAILING run of numstat-shaped lines; that trailing run is the churn block
    (empty for merges / the merges pass, which carry no --numstat -> whole remainder is body).
    """
    commits: list[dict] = []
    for chunk in output.split(RS):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        lines = chunk.split("\n")
        fields = lines[0].split(FS)
        if len(fields) < 7:
            continue
        sha, aI, cI, ae, an, parents, subject = fields[:7]
        # fields[7:] FS-rejoined is the first body line; degrades to "" when there is no 8th
        # field (e.g. the no-body synthetic parse_log record) without tightening the guard.
        body_first = FS.join(fields[7:])
        rest = lines[1:]
        # numstat block = the contiguous TRAILING run of numstat lines (git puts body first,
        # numstat last, nothing after). Edge: a body line that is itself EXACTLY two int-or-dash
        # tab-separated fields + a path would be miscounted as numstat - a rare, accepted case.
        cut = len(rest)
        while cut > 0 and _NUMSTAT_RE.match(rest[cut - 1]):
            cut -= 1
        # everything before the numstat block is the body; strip git's trailing blank separator
        body = "\n".join([body_first, *rest[:cut]]).rstrip("\n")
        ins = dele = files = 0
        for ln in rest[cut:]:
            parts = ln.split("\t")
            if len(parts) < 3:
                continue
            a, d = parts[0], parts[1]
            ins += 0 if a == "-" else int(a or 0)
            dele += 0 if d == "-" else int(d or 0)
            files += 1
        commits.append({
            "sha": sha, "authored_iso": aI, "committed_iso": cI,
            "author_email": ae, "author_name": an,
            "is_merge": 1 if len(parents.split()) > 1 else 0,
            "subject": subject, "body": body,
            "insertions": ins, "deletions": dele, "files_changed": files,
        })
    return commits


def _log(mirror_dir, merges: bool, since: str | None) -> str:
    args = ["log", "--all", "--pretty=format:" + _PRETTY]
    args.append("--merges" if merges else "--no-merges")
    if not merges:
        args.append("--numstat")
    if since:
        args.append(f"--since={since}")
    return _run_git(args, cwd=mirror_dir)


# ------------------------------------------------------------------ repos + marks

def get_highwater(conn, repo_id, source=SOURCE) -> str | None:
    row = conn.execute(
        "SELECT last_authored_utc FROM harvest_highwater WHERE repo_id=? AND source=?",
        (repo_id, source)).fetchone()
    return row[0] if row else None


def set_highwater(conn, repo_id, last_authored_utc, run_utc, source=SOURCE) -> None:
    conn.execute(
        "INSERT INTO harvest_highwater(repo_id, source, last_authored_utc, last_run_utc) "
        "VALUES (?,?,?,?) ON CONFLICT(repo_id, source) DO UPDATE SET "
        "last_authored_utc=excluded.last_authored_utc, last_run_utc=excluded.last_run_utc",
        (repo_id, source, last_authored_utc, run_utc))


# --------------------------------------------------------------------- harvest one

def harvest_mirror(conn, mirror_dir, remote_url, since=DEFAULT_SINCE, until=None,
                   full=False, machine=None, tz_name=None, meta=None,
                   github_full_name=None, is_fork=None, run_utc=None) -> int:
    """Harvest one bare mirror into `commits`. Returns the number of NEW commit rows.

    Window is applied on authored_date_local (LOCAL_TZ) in [since, until]. On a full run
    all history is scanned (author-date accurate). Incremental runs use the high-water mark
    (minus INCREMENTAL_SLACK_DAYS) as a `git log --since` lower bound; INSERT OR IGNORE keeps
    the overlap harmless. `git --since` filters on committer date, so a commit whose committer
    date lags its author date by more than the slack could be missed until the next `--full`
    (scheduled ops should run `--full` periodically - see AGENTS.md).
    """
    tz_name = tz_name or "America/Los_Angeles"
    meta = meta if meta is not None else store.repo_meta(conn)
    root = _root_commit(mirror_dir)
    repo_id = store.upsert_repo(conn, remote_url, root_commit=root, meta=meta,
                                github_full_name=github_full_name, is_fork=is_fork)

    git_since = None
    if not full:
        hw = get_highwater(conn, repo_id)
        if hw:
            git_since = _since_with_slack(hw, days=INCREMENTAL_SLACK_DAYS)

    records = parse_log(_log(mirror_dir, merges=False, since=git_since))
    records += parse_log(_log(mirror_dir, merges=True, since=git_since))

    added = 0
    max_utc = None
    for r in records:
        utc, local, date_local = timeutil.normalize(r["authored_iso"], tz_name)
        if since and date_local < since:
            continue
        if until and date_local > until:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO commits(sha, repo_id, author_email, author_name, "
            "authored_utc, authored_local, authored_date_local, committed_utc, subject, "
            "body, insertions, deletions, files_changed, is_merge) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["sha"], repo_id, r["author_email"], r["author_name"], utc, local,
             date_local, timeutil.normalize(r["committed_iso"], tz_name)[0], r["subject"],
             r["body"], r["insertions"], r["deletions"], r["files_changed"], r["is_merge"]),
        )
        added += cur.rowcount
        # --full backfill: an already-stored commit (rowcount==0, INSERT OR IGNORE left it
        # untouched) still has body NULL from migration 0005. UPDATE only its body - subject
        # and all other fields are unchanged, and `added` (INSERT rowcounts only) is unaffected.
        if full and cur.rowcount == 0:
            conn.execute("UPDATE commits SET body=? WHERE sha=?", (r["body"], r["sha"]))
        if machine:
            conn.execute(
                "INSERT OR IGNORE INTO commit_machines(sha, machine) VALUES (?,?)",
                (r["sha"], machine))
        if max_utc is None or utc > max_utc:
            max_utc = utc

    if max_utc:
        set_highwater(conn, repo_id, max_utc, run_utc or dbmod._utc_now())
    return added


# --------------------------------------------------------------- GitHub discovery

def discover_repos(accounts, token, fetch_json=None) -> list[dict]:
    """List repos for each configured GitHub account, correctly routed and de-duped.

    Delegates to harvest_github.discover_repos (Section 3.3), the single implementation of
    GitHub account routing: it pulls /user/repos (visibility=all; catches the token owner's
    PRIVATE repos plus any org/collaborator repos) filtered to the configured accounts, and
    for each account also tries /users/{account}/repos and /orgs/{account}/repos (tolerating
    404 on whichever one doesn't apply) so a user-not-org account like collaborator-gh still
    resolves. Live-verified on the hub 2026-07-08 (63 repos across danrichardson/
    ThroughlineTech/collaborator-gh). Returns [{name, full_name, clone_url, is_fork, language}].
    """
    raw = harvest_github.discover_repos(accounts, token, fetch_json=fetch_json)
    return [{
        "name": repo.get("name"),
        "full_name": repo.get("full_name"),
        "clone_url": repo.get("clone_url"),
        "is_fork": 1 if repo.get("fork") else 0,
        "language": repo.get("language"),
    } for repo in raw]


# ------------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="git_mirror harvester (Section 3.1)")
    ap.add_argument("db_path", nargs="?", default="worklog.db")
    ap.add_argument("--mirrors-root", default="/var/lib/worklog/mirrors")
    ap.add_argument("--since", default=DEFAULT_SINCE)
    ap.add_argument("--until", default=None)
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--env-file", default=str(secrets.DEFAULT_ENV),
                    help="dotenv file holding GITHUB_TOKEN, used to auto-discover + clone "
                         "repos for the configured github.accounts when --mirror is not given")
    ap.add_argument("--mirror", action="append", default=[],
                    help="path=remote_url to harvest one pre-cloned mirror directly, "
                         "bypassing GitHub auto-discovery (may be repeated)")
    args = ap.parse_args(argv)

    cfg = configmod.load()
    conn = dbmod.connect(args.db_path)
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, cfg)
    tz = configmod.local_tz(cfg)
    meta = store.repo_meta(conn)

    total = 0
    if args.mirror:
        for spec in args.mirror:
            path, remote = spec.split("=", 1)
            with conn:
                total += harvest_mirror(conn, path, remote, since=args.since, until=args.until,
                                        full=args.full, tz_name=tz, meta=meta)
    else:
        # No explicit --mirror specs: discover every repo for the configured GitHub
        # accounts, ensure a local bare mirror for each under --mirrors-root, then harvest
        # it. Without this branch `worklog harvest --sources git_mirror` was a silent
        # no-op (flagged in the Phase 3 audit) - it never actually cloned or scanned
        # anything.
        accounts = (cfg.get("github", {}) or {}).get("accounts", []) or []
        env = secrets.load_env(args.env_file)
        token = env.get("GITHUB_TOKEN")
        if not token:
            raise RuntimeError(
                "missing GITHUB_TOKEN in .env (needed to auto-discover repos for "
                "worklog.toml's [github] accounts; pass --mirror path=url explicitly to "
                "bypass discovery)")
        mirrors_root = Path(args.mirrors_root)
        repos = discover_repos(accounts, token)
        attempted = failed = 0
        for repo in repos:
            clone_url = repo.get("clone_url")
            full_name = repo.get("full_name")
            if not clone_url or not full_name:
                continue
            attempted += 1
            # Per-repo resilience: one repo's clone/fetch/parse failure must not abort the whole
            # harvest (and thus skip the harvest_runs recording in cli.cmd_harvest, which only
            # records when this main() RETURNS). Log the failure and keep going; a systemic
            # failure (every repo fails) still surfaces as a non-zero exit below.
            try:
                mirror_dir = mirrors_root / f"{full_name}.git"
                ensure_mirror(clone_url, mirror_dir, full=args.full, token=token)
                with conn:
                    total += harvest_mirror(conn, mirror_dir, clone_url, since=args.since,
                                            until=args.until, full=args.full, tz_name=tz, meta=meta,
                                            github_full_name=full_name, is_fork=repo.get("is_fork"))
            except Exception as e:  # noqa: BLE001 - intentional per-repo isolation
                failed += 1
                print(f"git_mirror: SKIP {full_name}: {e}", file=sys.stderr)
        print(f"git_mirror: {total} new commits ({attempted - failed}/{attempted} repos ok)")
        conn.close()
        # Non-zero only on a systemic failure (repos to do, but every one failed) so a couple of
        # transient/inaccessible repos don't flap the whole scheduled harvest as "failed".
        return 1 if attempted and failed == attempted else 0

    print(f"git_mirror: {total} new commits")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
