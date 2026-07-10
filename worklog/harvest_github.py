"""GitHub harvester (Section 3.3).

Lists accessible repos for configured accounts, enriches repos, and stores PRs/issues.
The PAT is read from the hub .env by the CLI; tests inject fetch_json directly.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config as configmod
from . import db as dbmod
from . import secrets
from . import seed as seedmod
from . import store

API_BASE = "https://api.github.com"
SOURCE = "github"
# GitHub's API requires a User-Agent (403s some endpoints without one); set it explicitly.
USER_AGENT = "worklog-harvester/1.0"
# Retry GitHub's transient statuses (secondary rate limits are 403/429; plus 5xx) with
# backoff so a rate-limit blip does not abort a multi-repo harvest.
RETRY_STATUSES = frozenset({403, 429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 5


def get_highwater(conn, repo_id: str, source: str = SOURCE) -> str | None:
    row = conn.execute(
        "SELECT last_authored_utc FROM harvest_highwater WHERE repo_id=? AND source=?",
        (repo_id, source)).fetchone()
    return row[0] if row else None


def set_highwater(conn, repo_id: str, last_utc: str, run_utc: str, source: str = SOURCE) -> None:
    conn.execute(
        "INSERT INTO harvest_highwater(repo_id, source, last_authored_utc, last_run_utc) "
        "VALUES (?,?,?,?) ON CONFLICT(repo_id, source) DO UPDATE SET "
        "last_authored_utc=excluded.last_authored_utc, last_run_utc=excluded.last_run_utc",
        (repo_id, source, last_utc, run_utc))


def _default_fetch_json(url: str, token: str | None):
    for attempt in range(RETRY_ATTEMPTS):
        req = urllib.request.Request(url)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", USER_AGENT)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in RETRY_STATUSES and attempt < RETRY_ATTEMPTS - 1:
                time.sleep(_backoff(e.headers.get("Retry-After"), attempt))
                continue
            raise
        except urllib.error.URLError:
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(2 ** attempt)
                continue
            raise


def _backoff(retry_after: str | None, attempt: int) -> float:
    """Honor a Retry-After header when present, else exponential 1/2/4/8s."""
    if retry_after:
        try:
            return min(float(retry_after), 30.0)
        except ValueError:
            pass
    return float(2 ** attempt)


def _url(path: str, query: dict | None = None) -> str:
    if not path.startswith("/"):
        path = "/" + path
    qs = urllib.parse.urlencode(query or {}, doseq=True)
    return f"{API_BASE}{path}" + (f"?{qs}" if qs else "")


def _iter_pages(path: str, token: str, fetch_json, query: dict | None = None):
    q = {"per_page": 100}
    q.update(query or {})
    page = 1
    while True:
        q["page"] = page
        data = fetch_json(_url(path, q), token)
        if isinstance(data, dict) and "items" in data:
            data = data["items"]
        if not data:
            return
        yield from data
        if not isinstance(data, list) or len(data) < 100:
            return
        page += 1


def discover_repos(accounts: list[str], token: str, fetch_json=None,
                   include_accessible: bool = True) -> list[dict]:
    """Return de-duped repo objects for configured GitHub accounts.

    /user/repos catches private repos visible to the PAT; /users and /orgs catch public
    account listings and org listings. Duplicates collapse by full_name.
    """
    fetch_json = fetch_json or _default_fetch_json
    wanted = {a.lower() for a in accounts}
    seen: dict[str, dict] = {}

    if include_accessible:
        for repo in _safe_pages("/user/repos", token, fetch_json, {
            "visibility": "all",
            "affiliation": "owner,collaborator,organization_member",
            "sort": "full_name",
        }):
            owner = ((repo.get("owner") or {}).get("login") or "").lower()
            if owner in wanted:
                _remember_repo(seen, repo)

    for account in accounts:
        for prefix in ("users", "orgs"):
            path = f"/{prefix}/{account}/repos"
            for repo in _safe_pages(path, token, fetch_json, {
                "type": "all",
                "sort": "full_name",
            }):
                _remember_repo(seen, repo)
    return list(seen.values())


def harvest(conn, cfg: dict, token: str, fetch_json=None, accounts: list[str] | None = None,
            fetch_languages: bool = True, full: bool = False,
            run_utc: str | None = None) -> dict[str, int]:
    """Harvest GitHub repo metadata, pull requests, and non-PR issues.

    Idempotent (upsert by id) and incremental via a per-repo high-water on max(updated_at):
    re-runs pass it as `since` to the issues endpoint and early-stop the updated-sorted PR
    scan, and skip the per-repo language call for repos already seen. `--full` ignores the
    mark and refetches everything. Correctness never depends on the mark - upserts make any
    overlap harmless.
    """
    fetch_json = fetch_json or _default_fetch_json
    accounts = accounts or ((cfg.get("github", {}) or {}).get("accounts", []) or [])
    meta = store.repo_meta(conn)
    run_utc = run_utc or dbmod._utc_now()
    counts = {"repos": 0, "prs": 0, "issues": 0, "tags": 0}
    for repo in discover_repos(accounts, token, fetch_json):
        full_name = repo["full_name"]
        clone_url = repo.get("clone_url") or f"https://github.com/{full_name}.git"
        with conn:
            repo_id = store.upsert_repo(conn, clone_url, github_full_name=full_name,
                                        is_fork=1 if repo.get("fork") else 0, meta=meta)
            hw = None if full else get_highwater(conn, repo_id)
            # Language rarely changes; only fetch it on the first harvest of a repo or --full.
            if fetch_languages and (full or hw is None):
                language = primary_language(full_name, token, fetch_json) or repo.get("language")
                if language:
                    store.upsert_repo(conn, clone_url, github_full_name=full_name,
                                      primary_language=language, meta=meta)
            counts["repos"] += 1
            prs, pr_max = harvest_prs(conn, repo_id, full_name, token, fetch_json, since=hw)
            issues, iss_max = harvest_issues(conn, repo_id, full_name, token, fetch_json, since=hw)
            # Fetch tags/releases every run (not gated on first-seen/--full): unlike a repo's
            # language, releases get published after the first harvest and the endpoints are
            # cheap. The (repo_id, name) upsert keeps re-runs idempotent.
            tags = harvest_tags(conn, repo_id, full_name, token, fetch_json)
            counts["prs"] += prs
            counts["issues"] += issues
            counts["tags"] += tags
            new_hw = max((u for u in (hw, pr_max, iss_max) if u), default=None)
            if new_hw:
                set_highwater(conn, repo_id, new_hw, run_utc)
    return counts


def harvest_prs(conn, repo_id: str, full_name: str, token: str, fetch_json,
                since: str | None = None) -> tuple[int, str | None]:
    """Upsert this repo's PRs; return (count, max updated_at seen). Sorted updated-desc so an
    incremental run can stop once it reaches a PR not updated since the high-water."""
    n = 0
    max_updated = None
    for pr in _safe_pages(f"/repos/{full_name}/pulls", token, fetch_json,
                          {"state": "all", "sort": "updated", "direction": "desc"}):
        updated = _ts(pr.get("updated_at"))
        if since and updated and updated <= since:
            break
        pr_id = f"{repo_id}:pr:{pr.get('number')}"
        conn.execute(
            "INSERT INTO github_prs(id, repo_id, number, title, author, state, "
            "created_utc, merged_utc, closed_utc, url, body) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  title=excluded.title, author=excluded.author, state=excluded.state, "
            "  created_utc=excluded.created_utc, merged_utc=excluded.merged_utc, "
            "  closed_utc=excluded.closed_utc, url=excluded.url, body=excluded.body",
            (pr_id, repo_id, pr.get("number"), pr.get("title"), _login(pr.get("user")),
             pr.get("state"), _ts(pr.get("created_at")), _ts(pr.get("merged_at")),
             _ts(pr.get("closed_at")), pr.get("html_url") or pr.get("url"), pr.get("body")),
        )
        n += 1
        if updated and (max_updated is None or updated > max_updated):
            max_updated = updated
    return n, max_updated


def harvest_issues(conn, repo_id: str, full_name: str, token: str, fetch_json,
                   since: str | None = None) -> tuple[int, str | None]:
    """Upsert this repo's non-PR issues; return (count, max updated_at seen). The GitHub issues
    endpoint filters server-side on `since` (updated_at); the updated-desc early-stop is a
    backstop for that."""
    query = {"state": "all", "sort": "updated", "direction": "desc"}
    if since:
        query["since"] = since
    n = 0
    max_updated = None
    for issue in _safe_pages(f"/repos/{full_name}/issues", token, fetch_json, query):
        if issue.get("pull_request"):
            continue
        updated = _ts(issue.get("updated_at"))
        if since and updated and updated <= since:
            break
        issue_id = f"{repo_id}:issue:{issue.get('number')}"
        conn.execute(
            "INSERT INTO github_issues(id, repo_id, number, title, author, state, "
            "created_utc, closed_utc, url, body) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  title=excluded.title, author=excluded.author, state=excluded.state, "
            "  created_utc=excluded.created_utc, closed_utc=excluded.closed_utc, "
            "  url=excluded.url, body=excluded.body",
            (issue_id, repo_id, issue.get("number"), issue.get("title"),
             _login(issue.get("user")), issue.get("state"), _ts(issue.get("created_at")),
             _ts(issue.get("closed_at")), issue.get("html_url") or issue.get("url"),
             issue.get("body")),
        )
        n += 1
        if updated and (max_updated is None or updated > max_updated):
            max_updated = updated
    return n, max_updated


def harvest_tags(conn, repo_id: str, full_name: str, token: str, fetch_json) -> int:
    """Upsert this repo's tags and releases into github_tags; return rows processed.

    Merges onto the (repo_id, name) PK so a tag and the release sharing its name collapse
    onto ONE row. Tags run first (is_release=0, only sets target_sha); releases run second
    (is_release=1) and overlay the release fields. The scoped DO UPDATE clauses guarantee a
    tag insert never resets is_release or clobbers release fields, and a release-only
    tag_name still lands. Idempotent by the PK - a re-run rewrites the same rows.
    """
    n = 0
    # Lightweight tags carry no cheap authored date, so created_utc stays NULL here; the
    # release row (if any) supplies it via published_at/created_at.
    for tag in _safe_pages(f"/repos/{full_name}/tags", token, fetch_json):
        name = tag.get("name")
        if not name:
            continue
        target_sha = (tag.get("commit") or {}).get("sha")
        conn.execute(
            "INSERT INTO github_tags(repo_id, name, target_sha, created_utc, is_release, "
            "release_name, release_body, url) "
            "VALUES (?,?,?,?,0,NULL,NULL,?) "
            "ON CONFLICT(repo_id, name) DO UPDATE SET "
            "  target_sha=COALESCE(excluded.target_sha, github_tags.target_sha)",
            (repo_id, name, target_sha, None, tag.get("html_url") or tag.get("url")),
        )
        n += 1
    for rel in _safe_pages(f"/repos/{full_name}/releases", token, fetch_json):
        name = rel.get("tag_name")
        if not name:
            continue
        created = _ts(rel.get("published_at") or rel.get("created_at"))
        conn.execute(
            "INSERT INTO github_tags(repo_id, name, target_sha, created_utc, is_release, "
            "release_name, release_body, url) "
            "VALUES (?,?,NULL,?,1,?,?,?) "
            "ON CONFLICT(repo_id, name) DO UPDATE SET "
            "  is_release=1, release_name=excluded.release_name, "
            "  release_body=excluded.release_body, "
            "  created_utc=COALESCE(excluded.created_utc, github_tags.created_utc), "
            "  url=COALESCE(excluded.url, github_tags.url)",
            (repo_id, name, created, rel.get("name"), rel.get("body"), rel.get("html_url")),
        )
        n += 1
    return n


def primary_language(full_name: str, token: str, fetch_json) -> str | None:
    """Return the language with the highest GitHub language byte count."""
    try:
        data = fetch_json(_url(f"/repos/{full_name}/languages"), token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if not isinstance(data, dict) or not data:
        return None
    return max(data.items(), key=lambda kv: kv[1])[0]


def _safe_pages(path: str, token: str, fetch_json, query: dict | None = None):
    try:
        yield from _iter_pages(path, token, fetch_json, query)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return
        raise


def _remember_repo(seen: dict[str, dict], repo: dict) -> None:
    full_name = repo.get("full_name")
    if full_name:
        seen.setdefault(full_name.lower(), repo)


def _login(value) -> str | None:
    if isinstance(value, dict):
        return value.get("login") or value.get("name")
    return value


def _ts(value) -> str | None:
    if value is None:
        return None
    s = str(value)
    return s[:-1] + "+00:00" if s.endswith("Z") else s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="GitHub harvester (Section 3.3)")
    ap.add_argument("db_path", nargs="?", default="worklog.db")
    ap.add_argument("--env-file", default=str(secrets.DEFAULT_ENV))
    ap.add_argument("--no-languages", action="store_true")
    ap.add_argument("--full", action="store_true",
                    help="ignore high-water marks and refetch all PRs/issues/languages")
    args = ap.parse_args(argv)

    cfg = configmod.load()
    env = secrets.load_env(args.env_file)
    token = env.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("missing GITHUB_TOKEN in .env")
    conn = dbmod.connect(args.db_path)
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, cfg)
    counts = harvest(conn, cfg, token, fetch_languages=not args.no_languages, full=args.full)
    print("github: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
