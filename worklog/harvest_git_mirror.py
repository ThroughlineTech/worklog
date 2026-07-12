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
        # Per-file numstat (ticket 51): the aggregate ins/dele/files below stay EXACTLY as before
        # (the oracle + churn views depend on them); file_stats ADDITIONALLY keeps the per-file
        # path + lines we already parse here and used to discard. parts[2] is the path; a rename
        # numstat line ("old => new") is stored AS-IS in path (an accepted edge - churn-by-dir
        # buckets it under whatever leading segment that string has). A binary file (- / -)
        # contributes 0/0 lines but STILL gets a row (it is a changed file).
        file_stats: list[dict] = []
        for ln in rest[cut:]:
            parts = ln.split("\t")
            if len(parts) < 3:
                continue
            a, d = parts[0], parts[1]
            f_ins = 0 if a == "-" else int(a or 0)
            f_del = 0 if d == "-" else int(d or 0)
            ins += f_ins
            dele += f_del
            files += 1
            file_stats.append({"path": parts[2], "insertions": f_ins, "deletions": f_del})
        commits.append({
            "sha": sha, "authored_iso": aI, "committed_iso": cI,
            "author_email": ae, "author_name": an,
            "is_merge": 1 if len(parents.split()) > 1 else 0,
            "subject": subject, "body": body,
            "insertions": ins, "deletions": dele, "files_changed": files,
            # merges (the merges pass carries no --numstat) naturally yield an empty file_stats.
            "file_stats": file_stats,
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
        # Per-file churn (ticket 51): populate commit_files from the numstat parse_log captured,
        # gated to MATCH the body-backfill discipline above - write for a newly-inserted commit
        # (rowcount==1), and for an already-stored commit ONLY under --full (backfill history);
        # skip an incremental re-see of an existing commit. INSERT OR IGNORE is idempotent via the
        # 0008 unique index on (sha, path) - a commit's per-file numstat is immutable, so ignoring
        # a re-insert is correct. Merges (no --numstat) carry empty file_stats -> no rows written.
        # Stays inside this repo's `with conn:` transaction (main()), the existing isolation
        # boundary, so a write failure rolls back only this repo - nothing broader.
        if cur.rowcount == 1 or (full and cur.rowcount == 0):
            for fs in r.get("file_stats", ()):
                conn.execute(
                    "INSERT OR IGNORE INTO commit_files(sha, path, insertions, deletions, lang) "
                    "VALUES (?,?,?,?,?)",
                    (r["sha"], fs["path"], fs["insertions"], fs["deletions"],
                     _lang_for_path(fs["path"])))
        if machine:
            conn.execute(
                "INSERT OR IGNORE INTO commit_machines(sha, machine) VALUES (?,?)",
                (r["sha"], machine))
        if max_utc is None or utc > max_utc:
            max_utc = utc

    if max_utc:
        set_highwater(conn, repo_id, max_utc, run_utc or dbmod._utc_now())
    return added


# ------------------------------------------------------- file corpus snapshot (6.3)
#
# Snapshot each repo's TEXT files (docs + manifests + source) from the bare mirror into
# repo_files, so the report agent (6.8/6.9) reads them as DB rows with NO live filesystem
# access at report time. Mirror-first: the tip tree of the mirror's HEAD is read with git
# plumbing (ls-tree + cat-file) against the bare repo - no working tree is ever checked out.

# Any file larger than this is skipped (a doc/manifest/source file this big is almost always
# generated/vendored/minified, not hand-authored narrative material worth storing).
SIZE_CAP = 262144  # 256 KB

# Extension (with dot, lowercased) -> language label. Membership here also drives inclusion:
# a file whose extension maps to a language is prose/config/source we want. Unknown ext -> None.
_LANG_BY_EXT = {
    # source
    ".py": "Python",
    ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".jsx": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin", ".kts": "Kotlin",
    ".swift": "Swift",
    ".rb": "Ruby",
    ".c": "C", ".h": "C",
    ".cpp": "C++", ".cc": "C++", ".cxx": "C++", ".hpp": "C++", ".hh": "C++",
    ".cs": "C#",
    ".sh": "Shell", ".bash": "Shell",
    ".css": "CSS", ".scss": "SCSS", ".sass": "Sass", ".less": "Less",
    ".html": "HTML", ".htm": "HTML",
    ".sql": "SQL",
    ".php": "PHP",
    ".pl": "Perl", ".pm": "Perl",
    ".lua": "Lua",
    ".r": "R",
    ".m": "Objective-C", ".mm": "Objective-C++",
    ".vue": "Vue", ".svelte": "Svelte",
    ".proto": "Protocol Buffers",
    ".gradle": "Gradle",
    # config / manifests
    ".toml": "TOML",
    ".yml": "YAML", ".yaml": "YAML",
    ".json": "JSON",
    ".xml": "XML",
    ".csproj": "MSBuild",
    ".ini": "INI", ".cfg": "INI",
    # prose / docs
    ".md": "Markdown", ".mdx": "Markdown",
    ".rst": "reStructuredText",
    ".adoc": "AsciiDoc",
    ".txt": "Text",
}

# Extensions counted as prose/docs (set is_doc=True). README* and anything under docs/ are
# ALSO treated as docs regardless of extension (handled in classify_file).
_DOC_EXTS = {".md", ".mdx", ".rst", ".adoc", ".txt"}

# Extension-less (or non-mapped) filenames that are still worth storing as manifests.
_INCLUDE_FILENAMES = {
    "dockerfile", "makefile", "gnumakefile", "rakefile", "gemfile", "procfile",
    "go.mod", "package.swift", "cmakelists.txt", "requirements.txt",
}

# Directory segments whose entire subtree is junk (deps, build output, vcs internals).
# Agent-tooling dirs (ticket 49 / Phase 7) are excluded too: their committed contents are
# session logs, transcripts, and machine config with no narrative value, and they otherwise
# starve the report budget (danrichardson/tradetrack2 committed .build/sessions/* logs that
# ranked ahead of real docs). .github is deliberately NOT here - CI manifests under
# .github/workflows carry real project-shape value.
_EXCLUDE_DIRS = {
    "node_modules", "dist", "build", "out", ".next", "target", ".git",
    "vendor", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache",
    ".build", ".understand-anything", ".claude", ".vscode", ".idea",
}

# Lockfiles: machine-generated, huge, no narrative value. Also any *.lock by suffix.
_LOCKFILE_NAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "cargo.lock", "gemfile.lock", "composer.lock",
}

# Binary / media / compiled artifacts by extension - never text worth decoding.
_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".bmp", ".tiff", ".webp",
    ".pdf", ".zip", ".gz", ".tar", ".tgz", ".bz2", ".xz", ".7z", ".rar",
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".mp3", ".wav", ".flac", ".ogg",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".class", ".jar", ".war", ".exe", ".dll", ".so", ".dylib", ".wasm",
    ".o", ".a", ".obj", ".bin", ".dat", ".db", ".sqlite", ".pyc", ".pyo", ".map",
}


def _lang_for_path(path) -> str | None:
    """Language label for a path's extension via _LANG_BY_EXT, or None if the ext is unknown.

    The SAME basename/extension logic classify_file uses (lowercase, split on '/', take the
    basename; dot = base.rfind('.'), ext = base[dot:] if dot > 0 else ""), factored out so
    commit_files.lang (ticket 51) is derived consistently with the repo_files corpus
    classification. classify_file calls this too, so the two can never drift.
    """
    base = path.replace("\\", "/").lower().split("/")[-1]
    dot = base.rfind(".")
    ext = base[dot:] if dot > 0 else ""  # dot>0 so leading-dot dotfiles have no "extension"
    return _LANG_BY_EXT.get(ext)


def classify_file(path, size):
    """Pure, unit-testable classifier. Returns (include: bool, is_doc: bool, lang: str|None).

    No git or DB access - decides purely from the path and size. EXCLUDE (junk dirs,
    lockfiles, binaries/media, oversize) takes priority over INCLUDE so a lockfile or an
    image never slips in on its extension.
    """
    lower = path.replace("\\", "/").lower()
    segs = lower.split("/")
    base = segs[-1]

    # junk directories anywhere in the path (node_modules/, dist/, .git/, ...)
    if any(seg in _EXCLUDE_DIRS for seg in segs[:-1]):
        return (False, False, None)
    # size cap (checked before lockfile/binary so an oversize source file is still excluded)
    if size is not None and size > SIZE_CAP:
        return (False, False, None)
    # lockfiles (before the manifest-by-extension include below can catch e.g. *-lock.json)
    if base in _LOCKFILE_NAMES or base.endswith(".lock"):
        return (False, False, None)

    dot = base.rfind(".")
    ext = base[dot:] if dot > 0 else ""  # dot>0 so leading-dot dotfiles have no "extension"

    # binaries / media / compiled artifacts
    if ext in _BINARY_EXTS:
        return (False, False, None)

    lang = _lang_for_path(path)  # same _LANG_BY_EXT lookup, shared with commit_files (ticket 51)
    in_docs_dir = "docs" in segs[:-1]
    is_readme = base.startswith("readme")
    is_doc = bool(ext in _DOC_EXTS or in_docs_dir or is_readme)

    include = (
        lang is not None            # any known source/config/doc extension
        or in_docs_dir              # op-docs / ADRs under docs/** regardless of extension
        or is_readme                # README, README.md, readme.txt, ...
        or base in _INCLUDE_FILENAMES  # Dockerfile, Makefile, go.mod, Package.swift, ...
    )
    if not include:
        return (False, False, None)
    return (True, is_doc, lang)


def _resolve_head(mirror_dir) -> str | None:
    """The HEAD commit SHA of the bare mirror, or None if HEAD is unresolvable (empty repo)."""
    try:
        return _run_git(["rev-parse", "--verify", "HEAD"], cwd=mirror_dir).strip() or None
    except RuntimeError:
        return None


def parse_ls_tree(output: str) -> list[tuple[str, int | None, str]]:
    """Parse `git ls-tree -r -l -z` output into [(blob_sha, size, path)].

    -z NUL-terminates records AND disables path quoting. Shared by the local mirror
    snapshot (_ls_tree below) and the git_ssh file-fetch for local-only repos (ticket 43,
    which runs the identically-shaped listing over SSH), so both transports classify the
    exact same entry set. Skips gitlinks (submodules) and any non-blob rows.
    """
    entries: list[tuple[str, int | None, str]] = []
    for rec in output.split("\x00"):
        if not rec:
            continue
        meta, _, fpath = rec.partition("\t")
        fields = meta.split()
        if len(fields) < 4 or not fpath:
            continue
        _mode, typ, blob_sha, size = fields[0], fields[1], fields[2], fields[3]
        if typ != "blob":  # skip gitlinks (submodules, type "commit") and any tree rows
            continue
        try:
            sz: int | None = int(size)
        except ValueError:
            sz = None
        entries.append((blob_sha, sz, fpath))
    return entries


def _ls_tree(mirror_dir, ref) -> list[tuple[str, int | None, str]]:
    """Recursive blob listing of `ref`'s tree from the BARE mirror (no working tree).

    Uses `ls-tree -r -l -z`: -r recurses (blobs only, no tree rows), -l adds the blob size,
    -z NUL-terminates records AND disables path quoting (parsed by parse_ls_tree).
    """
    return parse_ls_tree(_run_git(["ls-tree", "-r", "-l", "-z", ref], cwd=mirror_dir))


def _cat_blob(mirror_dir, blob_sha) -> bytes | None:
    """Raw blob bytes from the bare mirror, or None on failure. Bytes (not _run_git's text
    mode) so the caller can strict-decode UTF-8 itself and detect binary content."""
    proc = subprocess.run(
        ["git", "cat-file", "blob", blob_sha],
        cwd=str(mirror_dir), stdin=subprocess.DEVNULL, capture_output=True,
    )
    return proc.stdout if proc.returncode == 0 else None


def snapshot_repo_files(conn, mirror_dir, remote_url, *, meta=None, full=False,
                        github_full_name=None, run_utc=None) -> dict:
    """Snapshot one bare mirror's text corpus into repo_files. Returns a coverage dict.

    Mirror-first (v1, the only blocking scope): reads the tip tree of the mirror's HEAD via
    git plumbing - no checkout, no working tree. Incremental: a (repo_id, path) whose stored
    blob_sha already matches the ls-tree blob_sha is left untouched (no cat-file, no rewrite).
    Excluded (fork/vendored) repos are skipped entirely. `full` is accepted for signature
    symmetry with harvest_mirror; the blob_sha comparison already makes every run incremental.

    Coverage dict: {repo_id, covered, excluded, files_stored, files_unchanged,
    files_excluded, oversize, binary} (oversize/binary are diagnostic subsets of the files
    NOT stored). updated_utc is stamped with the harvest run time (run_utc), not each file's
    last-commit date - per-file dating would cost an extra git call per file (out of scope).
    """
    meta = meta if meta is not None else store.repo_meta(conn)
    root = _root_commit(mirror_dir)
    repo_id = store.upsert_repo(conn, remote_url, root_commit=root, meta=meta,
                                github_full_name=github_full_name)
    cov = {"repo_id": repo_id, "covered": False, "excluded": False,
           "files_stored": 0, "files_unchanged": 0, "files_excluded": 0,
           "oversize": 0, "binary": 0}

    row = conn.execute("SELECT is_excluded FROM repos WHERE repo_id=?", (repo_id,)).fetchone()
    if row and row[0]:
        cov["excluded"] = True
        return cov  # never snapshot excluded/fork-vendored repos (AC: "every non-excluded repo")

    head = _resolve_head(mirror_dir)
    if not head:
        cov["covered"] = True  # mirror reachable but empty (no HEAD) - 0 files, not an error
        return cov

    run_utc = run_utc or dbmod._utc_now()
    for blob_sha, size, fpath in _ls_tree(mirror_dir, head):
        include, is_doc, lang = classify_file(fpath, size)
        if not include:
            cov["files_excluded"] += 1
            if size is not None and size > SIZE_CAP:
                cov["oversize"] += 1
            continue
        # incremental skip: unchanged blob -> do not cat-file, do not rewrite the row
        prev = conn.execute(
            "SELECT blob_sha FROM repo_files WHERE repo_id=? AND path=?",
            (repo_id, fpath)).fetchone()
        if prev and prev[0] == blob_sha:
            cov["files_unchanged"] += 1
            continue
        raw = _cat_blob(mirror_dir, blob_sha)
        if raw is None or b"\x00" in raw:  # unreadable or contains NUL -> binary, skip
            cov["binary"] += 1
            continue
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:  # not valid UTF-8 text -> binary, skip
            cov["binary"] += 1
            continue
        # shared writer (ticket 43): identical rows whether snapshotted from the mirror
        # here or fetched over SSH by harvest_git_ssh.fetch_repo_files
        store.upsert_repo_file(conn, repo_id, fpath, blob_sha, size, lang, content,
                               is_doc, run_utc)
        cov["files_stored"] += 1

    cov["covered"] = True
    return cov


# ------------------------------------------------ doc/manifest evolution index (6.x / 7.5)
#
# repo_file_versions (migration 0010) is a HEAD-agnostic INDEX of every doc/manifest-tier file
# version: (repo_id, path, blob_sha, sha, authored_utc). NO diff text and NO blob content are
# stored - any version's content is recoverable from the mirror (git cat-file) and diffs are
# derived on demand at report time (report._project_evolution). Populated by walking the bare
# mirror's `git log --all --no-merges --raw --no-abbrev`, keeping only doc/manifest-tier paths.

# Raw-diff pretty: just the sha + authored ISO (no body); the --raw block follows per commit.
_RAW_PRETTY = f"{RS}%H{FS}%aI"
_ZERO_SHA = "0" * 40
# Dedicated high-water for the file-versions walk (see harvest_file_versions for the rationale).
SOURCE_VERSIONS = "git_mirror_versions"


def _log_raw(mirror_dir, since: str | None) -> str:
    """`git log --all --no-merges --raw --no-abbrev` over the bare mirror.

    RS/FS-delimited header (%H FS %aI) then a raw diff block per commit. `--raw --no-abbrev`
    emits one line per changed file: `:<srcmode> <dstmode> <srcsha40> <dstsha40> <STATUS>\\t<path>`
    (a rename/copy carries `<STATUS>\\t<old>\\t<new>`). Optional `--since` lower bound for the
    incremental walk (committer-date filtered, exactly like _log/harvest_mirror)."""
    args = ["log", "--all", "--no-merges", "--raw", "--no-abbrev",
            "--pretty=format:" + _RAW_PRETTY]
    if since:
        args.append(f"--since={since}")
    return _run_git(args, cwd=mirror_dir)


def parse_raw_log(output: str) -> list[dict]:
    """Parse `_log_raw` output into [{sha, authored_iso, files: [{blob_sha, status, path}]}].

    Each RS-bounded record is a header line (sha FS authored_iso) followed by the raw diff block.
    A raw line begins with ':'; its DST blob sha (fields[3]) is the version's content and STATUS
    (fields[4]) is M/A/D/R###/C###/T. For a rename/copy the tail carries `old TAB new`, so the
    NEW path is `rest.split(TAB)[-1]` (which is also just the path for a plain change). Non-':'
    lines (git's blank separator between header and block) are ignored, so blank-line placement is
    irrelevant. Deletes are surfaced (status D / dst all-zeros) for the caller to skip."""
    records: list[dict] = []
    for chunk in output.split(RS):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        lines = chunk.split("\n")
        header = lines[0].split(FS)
        if len(header) < 2:
            continue
        sha, authored_iso = header[0], header[1]
        files: list[dict] = []
        for ln in lines[1:]:
            if not ln.startswith(":"):
                continue
            meta, tab, rest = ln.partition("\t")
            if not tab:
                continue
            fields = meta[1:].split()  # strip the leading ':'
            if len(fields) < 5:
                continue
            dst_sha, status = fields[3], fields[4]
            path = rest.split("\t")[-1]  # rename/copy -> NEW path; plain change -> the path
            files.append({"blob_sha": dst_sha, "status": status, "path": path})
        records.append({"sha": sha, "authored_iso": authored_iso, "files": files})
    return records


def harvest_file_versions(conn, mirror_dir, remote_url, *, meta=None, full=False,
                          github_full_name=None, run_utc=None) -> dict:
    """Populate repo_file_versions (the doc/manifest evolution INDEX) from one bare mirror.

    Walks `git log --all --no-merges --raw --no-abbrev` and, for every DOC- or MANIFEST-tier file
    touched (classify_file gates junk dirs/lockfiles/binaries; report._repo_file_rank in (0, 1)
    keeps only the doc + manifest tiers), records an INDEX row (repo_id, path, blob_sha, sha,
    authored_utc) via INSERT OR IGNORE. NO diff or blob text is stored - every version's content
    is recoverable from the mirror (git cat-file) and diffs are derived on demand at report time.
    Deletes (status D / dst all-zeros) add no row; a rename/copy indexes its NEW path.

    Incremental via a DEDICATED high-water (SOURCE_VERSIONS), NOT git_mirror's: this runs right
    AFTER harvest_mirror in the CLI, which has ALREADY advanced git_mirror's high-water to THIS
    run's newest commit, so reusing that key would clamp the FIRST run to the last slack window
    and miss the full doc history. A separate version high-water reproduces harvest_mirror's own
    "first run walks all history, later runs walk [hw - slack, ...]" behavior independently.
    `--full` forces a complete rescan. INSERT OR IGNORE + the 0010 unique index make every run
    idempotent: an unchanged file emits no raw line -> no row, and a re-harvest adds zero rows.

    Returns {repo_id, versions_added, covered, excluded}. Excluded (fork/vendored) repos are
    skipped entirely, matching the repo_files snapshot hygiene."""
    from . import report  # local import: report imports query only; keeps the cycle out of load

    meta = meta if meta is not None else store.repo_meta(conn)
    root = _root_commit(mirror_dir)
    repo_id = store.upsert_repo(conn, remote_url, root_commit=root, meta=meta,
                                github_full_name=github_full_name)
    cov = {"repo_id": repo_id, "versions_added": 0, "covered": False, "excluded": False}

    row = conn.execute("SELECT is_excluded FROM repos WHERE repo_id=?", (repo_id,)).fetchone()
    if row and row[0]:
        cov["excluded"] = True
        return cov  # never index excluded/fork-vendored repos (mirror repo_files hygiene)

    git_since = None
    if not full:
        hw = get_highwater(conn, repo_id, source=SOURCE_VERSIONS)
        if hw:
            git_since = _since_with_slack(hw, days=INCREMENTAL_SLACK_DAYS)

    records = parse_raw_log(_log_raw(mirror_dir, since=git_since))

    added = 0
    max_utc = None
    for rec in records:
        # UTC is tz-independent (timeutil.normalize returns UTC first regardless of tz_name), so
        # no tz_name needs threading through this signature.
        utc = timeutil.normalize(rec["authored_iso"])[0]
        if max_utc is None or utc > max_utc:
            max_utc = utc
        for f in rec["files"]:
            if f["status"][:1] == "D" or f["blob_sha"] == _ZERO_SHA:
                continue  # deletion -> no version row
            path = f["path"]
            include, is_doc, _lang = classify_file(path, None)  # size unknown from --raw
            if not include:
                continue  # junk dir / lockfile / binary etc. (mirror repo_files hygiene)
            if report._repo_file_rank(path, is_doc) not in (0, 1):
                continue  # keep ONLY the doc (0) + manifest (1) tiers; source (2) is dropped
            cur = conn.execute(
                "INSERT OR IGNORE INTO repo_file_versions"
                "(repo_id, path, blob_sha, sha, authored_utc) VALUES (?,?,?,?,?)",
                (repo_id, path, f["blob_sha"], rec["sha"], utc))
            added += cur.rowcount

    if max_utc:
        set_highwater(conn, repo_id, max_utc, run_utc or dbmod._utc_now(),
                      source=SOURCE_VERSIONS)

    cov["versions_added"] = added
    cov["covered"] = True
    return cov


def count_pending_local_repos(conn) -> int:
    """Local-only repos (repo_id LIKE 'local:%', not excluded) with commits but NO repo_files
    rows yet - the tail the git_ssh file-fetch (ticket 43) covers whenever each repo's machine
    is next contacted. Shared by both harvesters' coverage summaries so a repo whose machine
    was offline this run stays visibly pending, never silently dropped."""
    return conn.execute(
        "SELECT COUNT(*) FROM repos r WHERE r.repo_id LIKE 'local:%' AND r.is_excluded = 0 "
        "AND EXISTS (SELECT 1 FROM commits c WHERE c.repo_id = r.repo_id) "
        "AND NOT EXISTS (SELECT 1 FROM repo_files f WHERE f.repo_id = r.repo_id)"
    ).fetchone()[0]


def _print_coverage_summary(conn, coverage) -> None:
    """One or two lines summarizing repo_files coverage, in the git_mirror: N ... style.

    Distinguishes mirror-covered vs excluded repos, and MAKES THE LOCAL-ONLY TAIL VISIBLE by
    reporting local-only repos (repo_id LIKE 'local:%') that have commits but no repo_files -
    those are fetched over SSH by the git_ssh harvester (ticket 43) once each machine is online.
    """
    covered = sum(1 for c in coverage if c.get("covered"))
    excluded = sum(1 for c in coverage if c.get("excluded"))
    files_stored = sum(c.get("files_stored", 0) for c in coverage)
    files_unchanged = sum(c.get("files_unchanged", 0) for c in coverage)
    print(f"repo_files: mirror-covered {covered} repos "
          f"({files_stored} files stored, {files_unchanged} unchanged), "
          f"excluded {excluded} repos")
    pending = count_pending_local_repos(conn)
    if pending:
        print(f"repo_files: SSH file-fetch pending for {pending} local-only repos "
              f"(fetched by the next git_ssh run with the machine online)")
    # commit_files per-file churn coverage (ticket 51). Local-only repos are AGGREGATE-ONLY:
    # scan.sh harvests them over SSH as subject-only rows with NO numstat, so their commits keep
    # aggregate insertions/deletions/files_changed but get no per-file commit_files rows.
    commit_file_rows = conn.execute("SELECT COUNT(*) FROM commit_files").fetchone()[0]
    print(f"commit_files: {commit_file_rows} per-file churn rows from mirror commits "
          f"(local-only SSH-scanned repos stay aggregate-only - no numstat, no per-file rows)")
    # repo_file_versions doc/manifest evolution index coverage (ticket 53). Populated only from
    # bare mirrors, so local-only (SSH-scanned) repos are SNAPSHOT-ONLY: repo_files carries their
    # HEAD state, but there is no version index and no on-demand diffs for them.
    version_rows = conn.execute("SELECT COUNT(*) FROM repo_file_versions").fetchone()[0]
    print(f"repo_file_versions: {version_rows} doc/manifest version-index rows from mirror "
          f"history (local-only SSH-scanned repos are snapshot-only - no version index, no "
          f"on-demand diffs)")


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
    run_utc = dbmod._utc_now()
    coverage: list[dict] = []  # per-repo repo_files snapshot records for the coverage summary

    total = 0
    if args.mirror:
        for spec in args.mirror:
            path, remote = spec.split("=", 1)
            with conn:
                total += harvest_mirror(conn, path, remote, since=args.since, until=args.until,
                                        full=args.full, tz_name=tz, meta=meta)
            # 6.3 file corpus snapshot, isolated in its own transaction + try so a snapshot
            # failure logs and skips THIS repo without rolling back its harvested commits.
            try:
                with conn:
                    coverage.append(snapshot_repo_files(conn, path, remote, meta=meta,
                                                        full=args.full, run_utc=run_utc))
            except Exception as e:  # noqa: BLE001 - per-repo snapshot isolation
                print(f"git_mirror: SKIP snapshot {remote}: {e}", file=sys.stderr)
            # 7.5 doc/manifest evolution index, same per-repo isolation - a failure logs and
            # skips only THIS repo's version index without touching its commits or snapshot.
            try:
                with conn:
                    harvest_file_versions(conn, path, remote, meta=meta,
                                          full=args.full, run_utc=run_utc)
            except Exception as e:  # noqa: BLE001 - per-repo version-index isolation
                print(f"git_mirror: SKIP file-versions {remote}: {e}", file=sys.stderr)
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
                # 6.3 file corpus snapshot AFTER commits are harvested, in its own transaction
                # + try so a snapshot failure logs and skips only THIS repo's snapshot without
                # rolling back its commits or flipping the repo to "failed".
                try:
                    with conn:
                        coverage.append(snapshot_repo_files(
                            conn, mirror_dir, clone_url, meta=meta, full=args.full,
                            github_full_name=full_name, run_utc=run_utc))
                except Exception as e:  # noqa: BLE001 - per-repo snapshot isolation
                    print(f"git_mirror: SKIP snapshot {full_name}: {e}", file=sys.stderr)
                # 7.5 doc/manifest evolution index AFTER the snapshot, its own transaction + try
                # so a version-index failure logs and skips only THIS repo's index.
                try:
                    with conn:
                        harvest_file_versions(
                            conn, mirror_dir, clone_url, meta=meta, full=args.full,
                            github_full_name=full_name, run_utc=run_utc)
                except Exception as e:  # noqa: BLE001 - per-repo version-index isolation
                    print(f"git_mirror: SKIP file-versions {full_name}: {e}", file=sys.stderr)
            except Exception as e:  # noqa: BLE001 - intentional per-repo isolation
                failed += 1
                print(f"git_mirror: SKIP {full_name}: {e}", file=sys.stderr)
        print(f"git_mirror: {total} new commits ({attempted - failed}/{attempted} repos ok)")
        _print_coverage_summary(conn, coverage)
        conn.close()
        # Non-zero only on a systemic failure (repos to do, but every one failed) so a couple of
        # transient/inaccessible repos don't flap the whole scheduled harvest as "failed".
        return 1 if attempted and failed == attempted else 0

    print(f"git_mirror: {total} new commits")
    _print_coverage_summary(conn, coverage)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
