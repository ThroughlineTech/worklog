"""Plane harvester (Section 3.4).

Enumerates every project in the configured workspace, pulls work items, and records
state-change activity. Authentication is X-API-Key from the hub .env only.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config as configmod
from . import db as dbmod
from . import resolve
from . import secrets
from . import seed as seedmod

DEFAULT_WORKSPACE = "throughline"
DEFAULT_BASE_URL = "https://plane.example.com"
SOURCE = "plane"
# Plane is fronted by Cloudflare, which 403s (error 1010) the default Python-urllib
# User-Agent. A plain identifying UA is enough to pass; verified live on the hub.
USER_AGENT = "worklog-harvester/1.0"

# Plane rebranded "Issues" -> "Work Items" in the UI; the REST path differs by deployed
# version. `/issues/` is the long-standing public-API segment (and the segment this harvester
# builds human URLs with); `/work-items/` is the newer alias. We try them in order and cache
# whichever the live instance actually serves, so the harvester works on either version
# instead of guessing (the endpoint choice is NOT catchable by a mocked-transport test).
WORK_ITEM_SEGMENTS = ("issues", "work-items")
# Retry only genuinely transient statuses with backoff. 403 is NOT retried: on this Plane a
# 403 means the token is not a member of that project (verified live - 10 of 32 projects),
# which is permanent, so list_work_items/list_activities SKIP a 403 project rather than retry
# or crash. A wrong-endpoint 404 is likewise not retried - it drives segment fallback.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 5


def _default_fetch_json(url: str, token: str | None):
    for attempt in range(RETRY_ATTEMPTS):
        req = urllib.request.Request(url)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        if token:
            req.add_header("X-API-Key", token)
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


def _url(base_url: str, path: str, query: dict | None = None) -> str:
    base = base_url.rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    qs = urllib.parse.urlencode(query or {}, doseq=True)
    return f"{base}{path}" + (f"?{qs}" if qs else "")


def _iter_cursor(base_url: str, path: str, token: str, fetch_json, query: dict | None = None):
    q = {"per_page": 100}
    q.update(query or {})
    cursor = None
    while True:
        if cursor:
            q["cursor"] = cursor
        data = fetch_json(_url(base_url, path, q), token)
        if isinstance(data, list):
            yield from data
            return
        results = data.get("results") if isinstance(data, dict) else None
        if results is None:
            results = data.get("data", []) if isinstance(data, dict) else []
        yield from results
        cursor = data.get("next_cursor") if isinstance(data, dict) else None
        if not cursor or not data.get("next_page_results"):
            return


def _work_item_segments(cache: dict | None) -> tuple[str, ...]:
    """Segments to try: the cached winner first, else both candidates."""
    if cache and cache.get("segment"):
        return (cache["segment"],)
    return WORK_ITEM_SEGMENTS


def list_projects(base_url: str, workspace_slug: str, token: str, fetch_json=None) -> list[dict]:
    """Return every Plane project in the workspace, following cursor pagination."""
    fetch_json = fetch_json or _default_fetch_json
    path = f"/api/v1/workspaces/{workspace_slug}/projects/"
    return list(_iter_cursor(base_url, path, token, fetch_json))


def list_work_items(base_url: str, workspace_slug: str, project_id: str, token: str,
                    fetch_json=None, segment_cache: dict | None = None) -> list[dict] | None:
    """Return every work item for one project, or None if the token cannot read it.

    Tries /issues/ then /work-items/ (or just the cached winner); a 404 falls through to the
    next candidate. A 403 means the token is not a member of this project - return None so the
    caller skips it (10 of 32 workspace projects are private to the token). Records the segment
    that worked in segment_cache so later projects skip the probe.
    """
    fetch_json = fetch_json or _default_fetch_json
    for seg in _work_item_segments(segment_cache):
        path = f"/api/v1/workspaces/{workspace_slug}/projects/{project_id}/{seg}/"
        try:
            items = list(_iter_cursor(base_url, path, token, fetch_json,
                                      {"expand": "assignees,state"}))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            if e.code == 403:
                return None
            raise
        if segment_cache is not None:
            segment_cache["segment"] = seg
        return items
    return []


def list_activities(base_url: str, workspace_slug: str, project_id: str, work_item_id: str,
                    token: str, fetch_json=None, segment_cache: dict | None = None) -> list[dict]:
    """Return every activity record for one work item, or [] if the endpoint is unavailable.

    The activity/history endpoint is not exposed by every self-hosted Plane's token API (404)
    and a work item may be in a project the token cannot read (403); neither must crash the
    harvest - both just mean no state events for this item.
    """
    fetch_json = fetch_json or _default_fetch_json
    for seg in _work_item_segments(segment_cache):
        path = (f"/api/v1/workspaces/{workspace_slug}/projects/{project_id}/"
                f"{seg}/{work_item_id}/activities/")
        try:
            return list(_iter_cursor(base_url, path, token, fetch_json))
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                continue
            raise
    return []


def list_comments(base_url: str, workspace_slug: str, project_id: str, work_item_id: str,
                  token: str, fetch_json=None, segment_cache: dict | None = None) -> list[dict]:
    """Return every comment for one work item, or [] if the endpoint is unavailable.

    Mirrors list_activities exactly: same /issues/ vs /work-items/ segment fallback via
    segment_cache, the same 403 (token not a member) / 404 (endpoint not exposed) tolerance,
    and the same cursor pagination. Either outcome just means no comments for this item.
    """
    fetch_json = fetch_json or _default_fetch_json
    for seg in _work_item_segments(segment_cache):
        path = (f"/api/v1/workspaces/{workspace_slug}/projects/{project_id}/"
                f"{seg}/{work_item_id}/comments/")
        try:
            return list(_iter_cursor(base_url, path, token, fetch_json))
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                continue
            raise
    return []


def project_slug_for(conn, cfg: dict, project: dict) -> str | None:
    """Map a Plane project to Worklog's project_slug using explicit config first.

    Then fall back to existing seeded project slugs and the repo resolver. Unknown projects
    stay NULL rather than inventing a new Worklog project.
    """
    plane_cfg = cfg.get("plane", {}) or {}
    explicit = {str(k).strip().lower(): v for k, v in
                (plane_cfg.get("project_slugs", {}) or {}).items()}
    candidates = _project_candidates(project)
    for c in candidates:
        if c in explicit:
            return explicit[c]

    existing = {r[0] for r in conn.execute("SELECT project_slug FROM projects")}
    for c in candidates:
        if c in existing:
            return c

    resolver = [(p, s) for p, s in conn.execute("SELECT pattern, project_slug FROM repo_resolver")]
    for c in candidates:
        slug = resolve.resolve_project(c, None, resolver)
        if slug:
            return slug
    return None


def get_highwater(conn, key: str, source: str = SOURCE) -> str | None:
    row = conn.execute(
        "SELECT last_authored_utc FROM harvest_highwater WHERE repo_id=? AND source=?",
        (key, source)).fetchone()
    return row[0] if row else None


def set_highwater(conn, key: str, last_utc: str, run_utc: str, source: str = SOURCE) -> None:
    conn.execute(
        "INSERT INTO harvest_highwater(repo_id, source, last_authored_utc, last_run_utc) "
        "VALUES (?,?,?,?) ON CONFLICT(repo_id, source) DO UPDATE SET "
        "last_authored_utc=excluded.last_authored_utc, last_run_utc=excluded.last_run_utc",
        (key, source, last_utc, run_utc))


def harvest(conn, cfg: dict, base_url: str, workspace_slug: str, token: str,
            fetch_json=None, include_events: bool = True, full: bool = False,
            run_utc: str | None = None) -> dict[str, int]:
    """Harvest all Plane projects/work items into plane_tickets and plane_events.

    Idempotent (upsert by id; events rebuilt per ticket) and incremental: a per-project
    high-water on max(updated_at) lets re-runs SKIP the expensive per-ticket activities
    fetch for work items that have not changed since the last run. `--full` ignores the
    high-water and rebuilds every ticket's events. Correctness never depends on the mark -
    upserts make any overlap harmless.
    """
    fetch_json = fetch_json or _default_fetch_json
    run_utc = run_utc or dbmod._utc_now()
    segment_cache: dict = {}
    projects = list_projects(base_url, workspace_slug, token, fetch_json)
    counts = {"projects": len(projects), "tickets": 0, "events": 0, "comments": 0,
              "skipped_projects": 0}
    for project in projects:
        project_id = str(project.get("id") or project.get("pk") or "")
        if not project_id:
            continue
        items = list_work_items(base_url, workspace_slug, project_id, token, fetch_json,
                                segment_cache)
        if items is None:  # token has no access to this project (403) - skip it
            counts["skipped_projects"] += 1
            continue
        slug = project_slug_for(conn, cfg, project)
        hw = None if full else get_highwater(conn, project_id)
        max_updated = hw
        for item in items:
            item_updated = _ts(item.get("updated_at") or item.get("updated_utc"))
            changed = full or hw is None or item_updated is None or item_updated > hw
            with conn:
                ticket_id = upsert_ticket(conn, base_url, workspace_slug, project, item, slug)
                counts["tickets"] += 1
                if include_events and changed:
                    conn.execute("DELETE FROM plane_events WHERE ticket_id=?", (ticket_id,))
                    for activity in list_activities(base_url, workspace_slug, project_id,
                                                    str(item.get("id")), token, fetch_json,
                                                    segment_cache):
                        event = state_event(activity)
                        if not event:
                            continue
                        insert_event(conn, ticket_id, event)
                        counts["events"] += 1
                    # Comments ride the SAME per-ticket expensive-fetch gate as events
                    # (include_events + changed). Delete-and-reinsert keeps re-harvest from
                    # duplicating rows and picks up new/edited comments whenever a ticket's
                    # updated_at bumps it back onto the changed path - no full re-pull needed.
                    conn.execute("DELETE FROM plane_comments WHERE ticket_id=?", (ticket_id,))
                    for comment in list_comments(base_url, workspace_slug, project_id,
                                                 str(item.get("id")), token, fetch_json,
                                                 segment_cache):
                        insert_comment(conn, ticket_id, comment_row(comment))
                        counts["comments"] += 1
            if item_updated and (max_updated is None or item_updated > max_updated):
                max_updated = item_updated
        if max_updated:
            with conn:
                set_highwater(conn, project_id, max_updated, run_utc)
    return counts


def upsert_ticket(conn, base_url: str, workspace_slug: str, project: dict, item: dict,
                  project_slug: str | None) -> str:
    """Insert/update one Plane work item. Returns the stored ticket id."""
    ticket_id = str(item.get("id") or f"{project.get('id')}:{item.get('sequence_id')}")
    conn.execute(
        "INSERT INTO plane_tickets(id, project, identifier, title, state, priority, assignee, "
        "estimate, created_utc, updated_utc, completed_utc, url, project_slug, description) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "  project=excluded.project, identifier=excluded.identifier, title=excluded.title, "
        "  state=excluded.state, priority=excluded.priority, assignee=excluded.assignee, "
        "  estimate=excluded.estimate, created_utc=excluded.created_utc, "
        "  updated_utc=excluded.updated_utc, completed_utc=excluded.completed_utc, "
        "  url=excluded.url, project_slug=excluded.project_slug, description=excluded.description",
        (
            ticket_id,
            _project_label(project),
            _identifier(project, item),
            item.get("name") or item.get("title"),
            _scalar(item.get("state")),
            item.get("priority"),
            _assignees(item.get("assignees")),
            _estimate(item.get("estimate_point") if "estimate_point" in item else item.get("estimate")),
            _ts(item.get("created_at") or item.get("created_utc")),
            _ts(item.get("updated_at") or item.get("updated_utc")),
            _ts(item.get("completed_at") or item.get("completed_utc")),
            _ticket_url(base_url, workspace_slug, project, item),
            project_slug,
            _description(item),
        ),
    )
    return ticket_id


def state_event(activity: dict) -> dict | None:
    """Normalize a Plane activity record into a state-transition row, or None."""
    field = str(activity.get("field") or activity.get("attribute") or
                activity.get("target") or "").lower()
    kind = str(activity.get("activity_type") or activity.get("type") or
               activity.get("verb") or "").lower()
    from_state = _scalar(activity.get("old_value") or activity.get("from_state") or
                         activity.get("old_state") or activity.get("old_identifier"))
    to_state = _scalar(activity.get("new_value") or activity.get("to_state") or
                       activity.get("new_state") or activity.get("new_identifier"))
    looks_like_state = field == "state" or "state" in field or "state" in kind
    explicit_state = any(k in activity for k in (
        "from_state", "to_state", "old_state", "new_state",
    ))
    if not looks_like_state and not explicit_state:
        return None
    if not (from_state or to_state):
        return None
    return {
        "type": kind or "state",
        "from_state": from_state,
        "to_state": to_state,
        "actor": _scalar(activity.get("actor") or activity.get("actor_detail") or
                         activity.get("created_by")),
        "at_utc": _ts(activity.get("created_at") or activity.get("updated_at") or
                      activity.get("at")),
    }


def insert_event(conn, ticket_id: str, event: dict) -> None:
    conn.execute(
        "INSERT INTO plane_events(ticket_id, at_utc, type, from_state, to_state, actor) "
        "VALUES (?,?,?,?,?,?)",
        (ticket_id, event["at_utc"], event["type"], event["from_state"],
         event["to_state"], event["actor"]),
    )


def comment_row(comment: dict) -> dict:
    """Normalize one Plane comment into a {at_utc, actor, body} row.

    Body prefers Plane's plain-text comment_stripped, else strips comment_html; actor and
    at_utc reuse the same _scalar / _ts normalizers used for activities.
    """
    body = comment.get("comment_stripped")
    body = str(body).strip() if body and str(body).strip() else _strip_html(
        comment.get("comment_html"))
    return {
        "at_utc": _ts(comment.get("created_at") or comment.get("updated_at")),
        "actor": _scalar(comment.get("actor") or comment.get("actor_detail") or
                         comment.get("created_by")),
        "body": body,
    }


def insert_comment(conn, ticket_id: str, row: dict) -> None:
    conn.execute(
        "INSERT INTO plane_comments(ticket_id, at_utc, actor, body) VALUES (?,?,?,?)",
        (ticket_id, row["at_utc"], row["actor"], row["body"]),
    )


def _project_candidates(project: dict) -> list[str]:
    raw = [project.get("id"), project.get("identifier"), project.get("name"),
           project.get("slug")]
    out: list[str] = []
    for value in raw:
        if value is None:
            continue
        s = str(value).strip().lower()
        if s:
            out.append(s)
            out.append(_slugify(s))
    return list(dict.fromkeys(out))


def _slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-")


def _project_label(project: dict) -> str | None:
    return project.get("identifier") or project.get("name") or project.get("id")


def _identifier(project: dict, item: dict) -> str | None:
    explicit = item.get("identifier") or item.get("issue_identifier")
    if explicit:
        return str(explicit)
    seq = item.get("sequence_id")
    prefix = project.get("identifier") or project.get("slug")
    if prefix and seq is not None:
        return f"{prefix}-{seq}"
    return str(seq) if seq is not None else None


def _ticket_url(base_url: str, workspace_slug: str, project: dict, item: dict) -> str | None:
    for key in ("url", "web_url", "html_url"):
        if item.get(key):
            return item[key]
    seq = item.get("sequence_id") or item.get("id")
    project_id = project.get("id")
    if project_id and seq:
        return f"{base_url.rstrip('/')}/{workspace_slug}/projects/{project_id}/issues/{seq}"
    return None


def _assignees(value) -> str | None:
    if not value:
        return None
    if not isinstance(value, list):
        return _scalar(value)
    parts = [_scalar(v) for v in value]
    return ", ".join(p for p in parts if p) or None


def _estimate(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("value") or value.get("key") or value.get("name")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _strip_html(value) -> str | None:
    """Reduce an HTML fragment to collapsed plain text, or None if empty."""
    if not value:
        return None
    text = re.sub(r"<[^>]+>", "", str(value))
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _description(item: dict) -> str | None:
    """Plain-text ticket body: prefer Plane's description_stripped, else strip description_html."""
    stripped = item.get("description_stripped")
    if stripped and str(stripped).strip():
        return str(stripped).strip()
    return _strip_html(item.get("description_html"))


def _scalar(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        for key in ("name", "display_name", "login", "email", "identifier", "id"):
            if value.get(key):
                return str(value[key])
        return None
    if isinstance(value, list):
        return _assignees(value)
    return str(value)


def _ts(value) -> str | None:
    if value is None:
        return None
    s = str(value)
    return s[:-1] + "+00:00" if s.endswith("Z") else s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Plane harvester (Section 3.4)")
    ap.add_argument("db_path", nargs="?", default="worklog.db")
    ap.add_argument("--env-file", default=str(secrets.DEFAULT_ENV))
    ap.add_argument("--workspace", default=None)
    ap.add_argument("--no-events", action="store_true")
    ap.add_argument("--full", action="store_true",
                    help="ignore high-water marks and rebuild every ticket's events")
    args = ap.parse_args(argv)

    cfg = configmod.load()
    env = secrets.load_env(args.env_file)
    token = env.get("PLANE_API_TOKEN") or env.get("PLANE_API_KEY")
    if not token:
        raise RuntimeError("missing PLANE_API_TOKEN or PLANE_API_KEY in .env")
    base_url = env.get("PLANE_BASE_URL") or DEFAULT_BASE_URL
    workspace = (args.workspace or env.get("PLANE_WORKSPACE_SLUG") or
                 (cfg.get("plane", {}) or {}).get("workspace_slug") or DEFAULT_WORKSPACE)

    conn = dbmod.connect(args.db_path)
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, cfg)
    counts = harvest(conn, cfg, base_url, workspace, token,
                     include_events=not args.no_events, full=args.full)
    print("plane: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
