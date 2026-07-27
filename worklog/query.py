"""Query core (docs/WORKFLOW.md Section 7): CLI/web-agnostic query functions over worklog.db.

One implementation, shared by the (future) `worklog` CLI (ticket 18) and the (future) web API
(Phase 4). Every function takes a `sqlite3.Connection` (as returned by `worklog.db.connect`)
plus its documented kwargs, and returns **structured rows** - plain `dict` objects (or a dict
of named lists/dicts for the multi-part results) - built via cursor.description so the shape
does not depend on the caller having set `conn.row_factory = sqlite3.Row` (db.connect() does,
but we do not rely on it). Nothing in this module prints or formats for a terminal; that is
strictly ticket 18's CLI's job.

Return-shape convention (documented once here, not repeated per function):
  - A function returning "rows" (recent, timeline, search's sub-lists, hours) returns
    `list[dict]`, one dict per row, column name -> value.
  - A function whose result has more structure than a flat row set (project, simultaneous,
    search) returns a single `dict` whose values are `list[dict]` (or nested dicts) -
    documented per function below.

Functions implement exactly the Section 7 surface: recent, project, simultaneous, hours,
timeline, search, narrate. `hours_factors` is a small bonus accessor (not in Section 7's
7-function list) that exposes the `config`-table intensity factors already created by
migration 0001 (`v_hours_factor`), so a UI can list/what-if them without hand-rolling SQL.

No new schema was needed: 0001_initial.sql already has every table/view this module reads
(v_dan_commits, v_daily_project, v_project_active_days, v_cooccurrence, v_hours_factor,
v_hours) plus the plain tables (plane_tickets, commit_machines) this module joins directly.
Week/day bucketing (which SQLite has no native ISO-week function for) is computed in Python
from `authored_date_local` after fetching day-granularity rows from `v_daily_project` - see
`_bucket_label`.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

# --------------------------------------------------------------------- internal helpers


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    """Run a query and return list[dict] using cursor.description for column names.

    Deliberately does not depend on conn.row_factory (works whether or not the caller used
    worklog.db.connect(), which sets row_factory = sqlite3.Row).
    """
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _kv(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> dict:
    """Run a two-column query and return it as a dict (key -> value)."""
    return {row[0]: row[1] for row in conn.execute(sql, params).fetchall()}


def _bucket_label(date_str: str, by: str) -> str:
    """Truncate a YYYY-MM-DD date to a bucket label for 'day' | 'week' | 'month'.

    - day:   the date itself ('2026-02-09').
    - week:  ISO-8601 week ('2026-W07'), computed via date.isocalendar() - SQLite has no
             native ISO-week function (strftime('%W', ...) is a non-ISO, Sunday/Monday-13
             scheme), so week bucketing is done here in Python after fetching day rows.
    - month: 'YYYY-MM' (matches v_hours.month exactly, so month buckets join straight in).
    """
    if by == "day":
        return date_str
    if by == "month":
        return date_str[:7]
    if by == "week":
        d = date.fromisoformat(date_str)
        iso_year, iso_week, _ = d.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"
    raise ValueError(f"unsupported bucket unit: {by!r} (expected 'day', 'week', or 'month')")


def _author_base_sql(author: str | None) -> tuple[str, tuple]:
    """Base row-source SQL + params for a given `author` filter.

    'dan' / 'primary' / None (the Section 7 default) reuse v_dan_commits (already Dan-only,
    non-merge, non-excluded-repo), joined back to `commits` for `subject` - v_dan_commits
    itself does not carry subject (see migration 0001); joining back to commits by sha for
    subject is the SAME pattern tests/test_harvest_git_mirror.py already uses, so this follows
    existing precedent rather than editing the view. Any other `author` value is treated as a
    case-insensitive substring match against author email/name, over v_active_commits
    (migration 0003) - the SAME is_merge/is_excluded-repo hygiene v_dan_commits applies,
    factored into one shared view rather than duplicated here, so e.g. recent(author='collaborator')
    is possible even though a collaborator is not seeded is_primary=1. This is a judgment call:
    Section 7 only documents the 'dan' default; nothing else in the spec defines non-Dan
    author queries.
    """
    if not author or author.strip().lower() in ("dan", "primary"):
        sql = (
            "SELECT d.sha, d.repo_id, d.author_email, d.author_name, d.authored_utc, "
            "d.authored_local, d.authored_date_local, c.subject, d.insertions, d.deletions, "
            "d.files_changed, d.project_slug, d.family "
            "FROM v_dan_commits d JOIN commits c ON c.sha = d.sha"
        )
        return sql, ()
    pat = f"%{author.strip().lower()}%"
    sql = (
        "SELECT sha, repo_id, author_email, author_name, authored_utc, authored_local, "
        "authored_date_local, subject, insertions, deletions, files_changed, project_slug, "
        "family FROM v_active_commits "
        "WHERE (lower(author_email) LIKE ? OR lower(author_name) LIKE ?)"
    )
    return sql, (pat, pat)


# ------------------------------------------------------------------------- 1. recent()


def recent(conn: sqlite3.Connection, days: int = 14, author: str = "dan") -> list[dict]:
    """Active projects in the last `days` days, ranked by (active_days, commits, churn) desc.

    Each row: project_slug, active_days, commits, churn, top_subjects (list[str], most recent
    first, up to 3), open_tickets (int, plane_tickets with completed_utc IS NULL).

    Window basis (documented judgment call): the "last N days" window ends at the MAX
    authored_date_local present in the (author-filtered) data, NOT wall-clock "today". This
    keeps the function deterministic for tests (no datetime.now() dependency) and is simpler
    than threading a fixed `now`/`until` through the signature the ticket specifies exactly as
    `recent(days=14, author='dan')`. A live deployment's harvested data is typically close to
    "now" anyway (hourly mirror-fetch), so in practice this tracks wall-clock closely.
    """
    base_sql, base_params = _author_base_sql(author)
    max_date = conn.execute(
        f"SELECT MAX(authored_date_local) FROM ({base_sql})", base_params
    ).fetchone()[0]
    if not max_date:
        return []
    since = (date.fromisoformat(max_date) - timedelta(days=max(days, 1) - 1)).isoformat()
    until = max_date

    ranked_sql = (
        f"WITH base AS ({base_sql}) "
        "SELECT project_slug, COUNT(*) AS commits, "
        "COALESCE(SUM(insertions),0) + COALESCE(SUM(deletions),0) AS churn, "
        "COUNT(DISTINCT authored_date_local) AS active_days "
        "FROM base "
        "WHERE project_slug IS NOT NULL AND authored_date_local >= ? AND authored_date_local <= ? "
        "GROUP BY project_slug "
        "ORDER BY active_days DESC, commits DESC, churn DESC"
    )
    rows = _rows(conn, ranked_sql, (*base_params, since, until))

    subj_sql = (
        f"WITH base AS ({base_sql}) "
        "SELECT project_slug, subject, authored_utc FROM base "
        "WHERE project_slug IS NOT NULL AND authored_date_local >= ? AND authored_date_local <= ? "
        "ORDER BY authored_utc DESC"
    )
    top_subjects: dict[str, list[str]] = {}
    for r in _rows(conn, subj_sql, (*base_params, since, until)):
        bucket = top_subjects.setdefault(r["project_slug"], [])
        if len(bucket) < 3 and r["subject"]:
            bucket.append(r["subject"])

    open_tickets = _kv(
        conn,
        "SELECT project_slug, COUNT(*) FROM plane_tickets "
        "WHERE project_slug IS NOT NULL AND completed_utc IS NULL GROUP BY project_slug",
    )

    for r in rows:
        r["top_subjects"] = top_subjects.get(r["project_slug"], [])
        r["open_tickets"] = open_tickets.get(r["project_slug"], 0)
    return rows


# ------------------------------------------------------------------------- 2. project()


def project(
    conn: sqlite3.Connection,
    slug: str,
    by: str = "week",
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """One project's full history: per-bucket activity, its tickets, and machines seen.

    Returns {"project_slug", "by", "buckets": [...], "tickets": [...], "machines": [...]}.
    - buckets: one row per bucket {"bucket", "commits", "churn", "active_days", "hours"}, day
      granularity aggregated in Python into day/week/month per `by` (see _bucket_label).
      `hours` is populated ONLY when by='month' (a straight join into v_hours - the Section 5
      hours model is inherently monthly, since intensity factors are keyed hours_factor.YYYY-MM;
      there is no well-defined sub-month hours split, so day/week buckets carry hours=None
      rather than fabricating one). NOTE: if since/until truncate a month, the reported hours
      value still reflects that project's full-month allocation (v_hours is not itself
      date-filtered) - this is a judgment call, documented rather than silently prorating.
    - tickets: ALL plane_tickets rows for this project_slug (not date-filtered by since/until -
      Section 7 does not specify filtering tickets to the commit window, and a ticket's
      created/updated timestamps are a different axis than commit activity).
    - machines: sorted distinct commit_machines.machine seen on this project's Dan commits
      (provenance/stack signal).
    """
    if by not in ("day", "week", "month"):
        raise ValueError(f"unsupported bucket unit: {by!r} (expected 'day', 'week', or 'month')")

    clauses = ["project_slug = ?"]
    params: list = [slug]
    if since:
        clauses.append("authored_date_local >= ?")
        params.append(since)
    if until:
        clauses.append("authored_date_local <= ?")
        params.append(until)
    daily = _rows(
        conn,
        f"SELECT authored_date_local, commits, churn FROM v_daily_project "
        f"WHERE {' AND '.join(clauses)} ORDER BY authored_date_local",
        tuple(params),
    )

    buckets: dict[str, dict] = {}
    for d in daily:
        label = _bucket_label(d["authored_date_local"], by)
        b = buckets.setdefault(
            label, {"bucket": label, "commits": 0, "churn": 0, "active_days": 0, "hours": None}
        )
        b["commits"] += d["commits"]
        b["churn"] += d["churn"]
        b["active_days"] += 1

    if by == "month":
        month_hours = _kv(conn, "SELECT month, hours FROM v_hours WHERE project_slug = ?", (slug,))
        for label, b in buckets.items():
            if label in month_hours:
                b["hours"] = month_hours[label]

    bucket_list = [buckets[k] for k in sorted(buckets)]

    tickets = _rows(
        conn, "SELECT * FROM plane_tickets WHERE project_slug = ? ORDER BY created_utc", (slug,)
    )

    machines = sorted(
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT cm.machine FROM commit_machines cm "
            "JOIN v_dan_commits d ON d.sha = cm.sha WHERE d.project_slug = ?",
            (slug,),
        ).fetchall()
    )

    return {"project_slug": slug, "by": by, "buckets": bucket_list, "tickets": tickets, "machines": machines}


# --------------------------------------------------------------------- 3. simultaneous()


def simultaneous(
    conn: sqlite3.Connection,
    by: str = "week",
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """Per-bucket active projects + shares, plus the project x project co-occurrence matrix.

    Returns {"by", "buckets": [...], "cooccurrence": [...]}.
    - buckets: [{"bucket", "total_commits", "projects": [{"project_slug", "commits", "churn",
      "active_days", "share"}, ...]}], `share` = project's fraction of that bucket's total
      commits (the activity measure used here is commit count; churn/active-days are also
      returned per project so a UI can re-weight if desired).
    - cooccurrence: [{"project_a", "project_b", "shared_active_days"}]. When since/until are
      BOTH omitted this is exactly `SELECT * FROM v_cooccurrence` (whole-history). When either
      is given, v_cooccurrence itself is NOT date-filtered (it aggregates over all history), so
      we re-run the same join logic as a parameterized query over v_daily_project restricted to
      the window, rather than filtering the view's already-aggregated output (which would be
      wrong - shared_active_days needs to be recomputed over the restricted day set, not
      filtered after the fact). Co-occurrence granularity is always shared ACTIVE DAYS
      regardless of `by` (matching v_cooccurrence's semantics) - `by` only controls the
      per-bucket project/share breakdown above it.
    """
    if by not in ("day", "week", "month"):
        raise ValueError(f"unsupported bucket unit: {by!r} (expected 'day', 'week', or 'month')")

    clauses = ["project_slug IS NOT NULL"]
    params: list = []
    if since:
        clauses.append("authored_date_local >= ?")
        params.append(since)
    if until:
        clauses.append("authored_date_local <= ?")
        params.append(until)
    daily = _rows(
        conn,
        f"SELECT authored_date_local, project_slug, commits, churn FROM v_daily_project "
        f"WHERE {' AND '.join(clauses)} ORDER BY authored_date_local",
        tuple(params),
    )

    by_bucket: dict[str, dict[str, dict]] = {}
    for d in daily:
        label = _bucket_label(d["authored_date_local"], by)
        per_project = by_bucket.setdefault(label, {})
        p = per_project.setdefault(
            d["project_slug"],
            {"project_slug": d["project_slug"], "commits": 0, "churn": 0, "active_days": 0},
        )
        p["commits"] += d["commits"]
        p["churn"] += d["churn"]
        p["active_days"] += 1

    buckets = []
    for label in sorted(by_bucket):
        projects = list(by_bucket[label].values())
        total_commits = sum(p["commits"] for p in projects)
        for p in projects:
            p["share"] = (p["commits"] / total_commits) if total_commits else 0.0
        projects.sort(key=lambda p: p["commits"], reverse=True)
        buckets.append({"bucket": label, "total_commits": total_commits, "projects": projects})

    if since or until:
        cc_clauses = []
        cc_params: list = []
        if since:
            cc_clauses.append("a.authored_date_local >= ?")
            cc_params.append(since)
        if until:
            cc_clauses.append("a.authored_date_local <= ?")
            cc_params.append(until)
        where = " AND " + " AND ".join(cc_clauses) if cc_clauses else ""
        cooccurrence = _rows(
            conn,
            "SELECT a.project_slug AS project_a, b.project_slug AS project_b, "
            "COUNT(*) AS shared_active_days "
            "FROM v_daily_project a JOIN v_daily_project b "
            "ON a.authored_date_local = b.authored_date_local AND a.project_slug < b.project_slug"
            + where
            + " GROUP BY a.project_slug, b.project_slug",
            tuple(cc_params),
        )
    else:
        cooccurrence = _rows(
            conn, "SELECT project_a, project_b, shared_active_days FROM v_cooccurrence"
        )

    return {"by": by, "buckets": buckets, "cooccurrence": cooccurrence}


# ---------------------------------------------------------------------------- 4. hours()


def hours(conn: sqlite3.Connection, by: str = "month", project: str | None = None) -> list[dict]:
    """The Section 5 hours model, read straight from v_hours (never re-derived here).

    by='month' (default): one row per (month, project_slug) exactly as v_hours defines it -
      month, project_slug, commits, active_days, month_active_days, factor, month_hours,
      blend, hours. This is the shape oracle.monthly_hours/project_hours roll up from, so
      SUM(hours) grouped by month or by project_slug over this reproduces those exactly.
    by='project': rolled up across the whole window per project_slug - {"project_slug",
      "commits", "active_days", "hours"} (SUM over months) - mirrors oracle.project_hours'
      shape without forking the hours math (still SUM(v_hours.hours)).
    project: optional project_slug filter, applied in both modes.
    """
    if by == "month":
        clauses = []
        params: list = []
        if project:
            clauses.append("project_slug = ?")
            params.append(project)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return _rows(
            conn,
            "SELECT month, project_slug, commits, active_days, month_active_days, "
            "factor, month_hours, blend, hours FROM v_hours" + where + " ORDER BY month, project_slug",
            tuple(params),
        )
    if by == "project":
        clauses = []
        params = []
        if project:
            clauses.append("project_slug = ?")
            params.append(project)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return _rows(
            conn,
            "SELECT project_slug, SUM(commits) AS commits, SUM(active_days) AS active_days, "
            "SUM(hours) AS hours FROM v_hours" + where + " GROUP BY project_slug ORDER BY hours DESC",
            tuple(params),
        )
    raise ValueError(f"unsupported by={by!r} (expected 'month' or 'project')")


# ------------------------------------------------------- 4b. hours_window() (ticket 6.7)


def hours_window(
    conn: sqlite3.Connection,
    since: str | None = None,
    until: str | None = None,
    projects: list[str] | None = None,
) -> dict:
    """Date-windowed, group-aware re-derivation of the Section 5 hours model (ticket 6.7).

    v_hours / query.hours() is whole-history monthly with no since/until. This adds a
    date-windowed view WITHOUT touching canonical v_hours (the ~982h oracle depends on it):
    it PRORATES each (month, project) hours value from v_hours at the MONTH level -

        windowed_hours(month, project) = v_hours.hours(month, project) * ratio(month)
        ratio(month) = window_active_days(month) / v_hours.month_active_days(month)

    where window_active_days(month) = COUNT(DISTINCT authored_date_local) over the mapped set
    (v_dan_commits, project_slug NOT NULL) restricted to [since, until] within that month, and
    the DENOMINATOR is v_hours.month_active_days (the canonical view's own month denominator),
    so the model stays consistent with v_hours by construction. Because scaling the month total
    and scaling each project's slice by the SAME ratio are equivalent, this is exactly the
    ticket's "prorate the month total by active-days-in-window / month-active-days", distributed
    by the full-month blend already baked into v_hours.hours (never re-derived here).

    Guarantees (the acceptance criteria):
      - since=None AND until=None: SHORT-CIRCUITED to return v_hours.hours UNSCALED, so the
        windowed rows equal v_hours ROW-FOR-ROW (ratio would be 1.0 for every month anyway; the
        short-circuit returns the identical float, making the equality airtight).
      - A whole-month-aligned window (month fully inside [since, until]): window_active_days ==
        month_active_days -> ratio 1.0 -> reconciles EXACTLY to v_hours for that month.
      - A partial month: window_active_days < month_active_days -> the month total and every
        project slice scale by that ratio.
      - A month entirely OUTSIDE the window: window_active_days = 0 -> ratio 0 -> rows dropped.

    `projects` (optional, an already-resolved list of project_slugs from resolve_projects())
    FILTERS the returned per-project rows to this set. It does NOT change the proration ratio -
    ratio is a month-level quantity computed over the FULL mapped set (not filtered by
    `projects`), so a group/theme total is simply the sum of that group's windowed slices.

    Returns a dict:
      {"since", "until",
       "rows":       [{"month", "project_slug", "hours"}, ...],   # windowed + filtered, ORDER BY month, project_slug
       "by_month":   [{"month", "hours"}, ...],                   # sum over filtered projects, ordered by month
       "by_project": [{"project_slug", "hours"}, ...],            # sum over months, ordered by hours desc
       "total":      float,                                       # grand total over filtered rows
       "cumulative": [{"month", "cumulative_hours"}, ...]}        # running total by month, ordered

    Bad input: since > until (both given) raises plain ValueError (web.py maps it to 400);
    otherwise permissive. v_hours, the migrations, oracle.py, and query.hours() are all left
    untouched - this is purely additive.
    """
    if since and until and since > until:
        raise ValueError(f"since ({since!r}) must not be after until ({until!r})")

    # Canonical per-(month, project) hours straight from v_hours - carrying the view's own
    # month_active_days as the proration DENOMINATOR keeps the model consistent with v_hours.
    vh_rows = _rows(
        conn,
        "SELECT month, project_slug, hours, month_active_days FROM v_hours "
        "ORDER BY month, project_slug",
    )

    # window_active_days per month over the FULL mapped set. The `projects` filter must NOT
    # touch this numerator/denominator (see docstring). None sentinel = no window -> ratio 1.0.
    if since is None and until is None:
        window_active = None
    else:
        clauses = ["project_slug IS NOT NULL"]
        params: list = []
        if since:
            clauses.append("authored_date_local >= ?")
            params.append(since)
        if until:
            clauses.append("authored_date_local <= ?")
            params.append(until)
        window_active = _kv(
            conn,
            "SELECT substr(authored_date_local, 1, 7) AS month, "
            "COUNT(DISTINCT authored_date_local) AS wad "
            "FROM v_dan_commits WHERE " + " AND ".join(clauses) + " GROUP BY month",
            tuple(params),
        )

    projects_set = set(projects) if projects is not None else None

    rows: list[dict] = []
    for r in vh_rows:
        if window_active is None:
            rat = 1.0
        else:
            mad = r["month_active_days"]
            rat = (window_active.get(r["month"], 0) / mad) if mad else 0.0
        if rat == 0.0:
            continue  # month entirely outside the window - drop
        if projects_set is not None and r["project_slug"] not in projects_set:
            continue
        h = r["hours"]
        # No-window short-circuit (or a NULL-factor month): pass the exact v_hours value.
        windowed = h if (window_active is None or h is None) else h * rat
        rows.append({"month": r["month"], "project_slug": r["project_slug"], "hours": windowed})

    # by_month: sum over filtered projects per month, ordered by month.
    by_month_map: dict[str, float] = {}
    for r in rows:
        by_month_map[r["month"]] = by_month_map.get(r["month"], 0.0) + (r["hours"] or 0.0)
    by_month = [{"month": m, "hours": by_month_map[m]} for m in sorted(by_month_map)]

    # by_project: sum over months per project, ordered by hours desc.
    by_project_map: dict[str, float] = {}
    for r in rows:
        by_project_map[r["project_slug"]] = by_project_map.get(r["project_slug"], 0.0) + (r["hours"] or 0.0)
    by_project = [
        {"project_slug": p, "hours": h}
        for p, h in sorted(by_project_map.items(), key=lambda kv: kv[1], reverse=True)
    ]

    total = sum((r["hours"] or 0.0) for r in rows)

    # cumulative: running total by month (ordered).
    cumulative: list[dict] = []
    running = 0.0
    for entry in by_month:
        running += entry["hours"]
        cumulative.append({"month": entry["month"], "cumulative_hours": running})

    return {
        "since": since,
        "until": until,
        "rows": rows,
        "by_month": by_month,
        "by_project": by_project,
        "total": total,
        "cumulative": cumulative,
    }


# ------------------------------------------------------------------------- 5. timeline()


def timeline(conn: sqlite3.Connection, since: str | None = None, until: str | None = None) -> list[dict]:
    """Gantt rows: one row per (project, day) with an intensity measure, spanning the window.

    Returns list[dict] {"project_slug", "bucket", "commits", "churn"}. Bucket granularity is
    DAY (the finest v_daily_project offers) - Section 7's signature is `timeline(since, until)`
    with no `by` parameter, so day is the one unambiguous default; the web UI's Gantt zoom
    (day/week/month, per docs/WORKFLOW.md Section 7 "Web UI pages") re-buckets client-side or
    via `_bucket_label` as needed. `commits` is the primary intensity measure; `churn` rides
    along as a secondary one.
    """
    clauses = ["project_slug IS NOT NULL"]
    params: list = []
    if since:
        clauses.append("authored_date_local >= ?")
        params.append(since)
    if until:
        clauses.append("authored_date_local <= ?")
        params.append(until)
    return _rows(
        conn,
        f"SELECT project_slug, authored_date_local AS bucket, commits, churn "
        f"FROM v_daily_project WHERE {' AND '.join(clauses)} "
        "ORDER BY authored_date_local, project_slug",
        tuple(params),
    )


# ------------------------------------------------------------------- churn_by_area()


def churn_by_area(
    conn: sqlite3.Connection,
    since: str | None = None,
    until: str | None = None,
    projects: list[str] | None = None,
    by: str = "dir",
) -> list[dict]:
    """Per-file churn (commit_files, ticket 51) aggregated by top-level directory or by language.

    Joins commit_files to v_dan_commits ON sha, so it credits ONLY Dan's non-merge,
    non-excluded commits and inherits the date + project columns - consistent with the rest of
    the query core. Windowed on d.authored_date_local (since/until), with an optional projects
    filter on d.project_slug IN (...).

    - by="dir":  area = the TOP-LEVEL directory of cf.path (its first path segment); a file at
      the repo root buckets under "(root)". The directory bucket is computed in PYTHON (fetch
      rows, bucket) - matching how timeline()/_bucket_label bucket in Python, not in SQL.
    - by="lang": area = cf.lang; NULL/empty maps to the stable label "(unknown)".

    Returns list[dict] {"area", "insertions", "deletions", "churn", "files"} (churn =
    insertions+deletions; files = commit_files row count), sorted by churn DESC then area ASC.
    Unknown `by` raises plain ValueError (web.py's global handler maps it to HTTP 400).
    """
    if by not in ("dir", "lang"):
        raise ValueError(f"unsupported area unit: {by!r} (expected 'dir' or 'lang')")

    clauses: list[str] = []
    params: list = []
    if since:
        clauses.append("d.authored_date_local >= ?")
        params.append(since)
    if until:
        clauses.append("d.authored_date_local <= ?")
        params.append(until)
    if projects:
        clauses.append("d.project_slug IN (" + ",".join("?" for _ in projects) + ")")
        params.extend(projects)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

    rows = _rows(
        conn,
        "SELECT cf.path, cf.lang, cf.insertions, cf.deletions "
        "FROM commit_files cf JOIN v_dan_commits d ON d.sha = cf.sha" + where,
        tuple(params),
    )

    agg: dict[str, dict] = {}
    for r in rows:
        if by == "lang":
            area = r["lang"] if r["lang"] else "(unknown)"
        else:
            path = (r["path"] or "").replace("\\", "/")
            area = path.split("/", 1)[0] if "/" in path else "(root)"
        a = agg.setdefault(
            area, {"area": area, "insertions": 0, "deletions": 0, "churn": 0, "files": 0}
        )
        ins = r["insertions"] or 0
        dele = r["deletions"] or 0
        a["insertions"] += ins
        a["deletions"] += dele
        a["churn"] += ins + dele
        a["files"] += 1

    return sorted(agg.values(), key=lambda a: (-a["churn"], a["area"]))


# --------------------------------------------------------------------------- 6. search()


def search(conn: sqlite3.Connection, text: str) -> dict:
    """Commits (subject) + plane_tickets (title) matching `text` (case-insensitive substring).

    Returns {"commits": [...], "tickets": [...]} - a single dict of two tagged lists rather
    than one merged/interleaved list, so callers do not need a "kind" discriminator field and
    each list keeps its own natural column set. commits rows come from v_dan_commits joined
    back to `commits` for `subject` (the view itself does not carry subject; see migration
    0001 and the same join pattern already used by tests/test_harvest_git_mirror.py), so
    search only ever surfaces Dan's credited, non-excluded activity, consistent with every
    other function here; tickets rows are all plane_tickets regardless of project/state.
    """
    pat = f"%{text.strip().lower()}%"
    commits = _rows(
        conn,
        "SELECT d.sha, d.repo_id, d.project_slug, d.authored_date_local, c.subject "
        "FROM v_dan_commits d JOIN commits c ON c.sha = d.sha "
        "WHERE lower(c.subject) LIKE ? ORDER BY d.authored_date_local DESC",
        (pat,),
    )
    tickets = _rows(
        conn,
        "SELECT id, identifier, title, state, project_slug, url, completed_utc FROM plane_tickets "
        "WHERE lower(title) LIKE ? ORDER BY updated_utc DESC",
        (pat,),
    )
    return {"commits": commits, "tickets": tickets}


# -------------------------------------------------------------------------- 7. narrate()


def narrate(result, **kwargs):
    """Optional prose narration over a query-core result (Phase 5 / ticket 25, off by default).

    Section 7's `narrate(result)` entry point. Delegates to `worklog.narration` (which holds the
    api-router `/v1/chat` request/transport, kept out of this pure-query module), behind the
    CLI `--narrate` flag and the web UI toggle. Returns None - never raises - when the api-router
    is unconfigured/unreachable, so the default data-first path is unaffected. `kwargs` forward
    the narration knobs (apirouter_url, apirouter_key, tier, env_path, fetch, timeout, max_tokens)
    for tests.
    """
    from . import narration

    return narration.narrate(result, **kwargs)


# ---------------------------------------------------------------- bonus: hours_factors()


def hours_factors(conn: sqlite3.Connection) -> list[dict]:
    """The configurable hours-model intensity factors (v_hours_factor over the `config`
    table), so a UI can list current factors and re-run "what-if" intensities (Section 5 /
    ticket body: "Expose the hours factors in a config table so the UI can re-run what-if
    intensities"). Not one of the Section 7 seven functions; a small convenience accessor
    over schema that already exists (migration 0001), added here since it is directly what
    that sentence of the ticket body asks for and belongs in the same CLI/web-agnostic core.
    """
    return _rows(conn, "SELECT month, factor FROM v_hours_factor ORDER BY month")


# ---------------------------------------------- grouping: groups() / resolve_projects()


def groups(conn: sqlite3.Connection) -> list[dict]:
    """The cross-reference report groups (Section 6.6 report_groups registry).

    Returns [{"group_slug": ..., "members": [project_slug, ...]}], one dict per group,
    groups ordered by group_slug and each group's members ordered by ordinal (the toml
    registry order the seed persisted). One SELECT over report_groups.
    """
    out: dict[str, list[str]] = {}
    for r in _rows(
        conn, "SELECT group_slug, project_slug FROM report_groups ORDER BY group_slug, ordinal"
    ):
        out.setdefault(r["group_slug"], []).append(r["project_slug"])
    return [{"group_slug": g, "members": m} for g, m in out.items()]


def project_list(conn: sqlite3.Connection) -> list[dict]:
    """All projects with the picker-relevant metadata (Section 6.11 report page).

    Returns [{"project_slug", "display_name", "family", "domain", "status"}], one dict per
    project, ORDER BY project_slug. A thin listing accessor the Report SPA page needs to build
    its selection controls (a single project picker, an ad-hoc multi-select, and the distinct
    `family` list) - no other query function exposes the projects registry itself. Not one of
    the Section 7 seven functions; a small convenience accessor over the projects table (plus
    its 0005 `domain` column), in the same spirit as hours_factors()/groups() above.
    """
    return _rows(
        conn,
        "SELECT project_slug, display_name, family, domain, status FROM projects "
        "ORDER BY project_slug",
    )


def landed_since(conn: sqlite3.Connection, slug: str, since: str | None) -> dict:
    """What has landed for one project in the interval (since, now] - the deep-dive staleness
    banner's "what changed since this dive was written" (Plan C, brief 12).

    `since` is an ISO timestamp (a dive's created_utc); a None/blank `since` bounds no interval and
    returns zeroes (a dive with no stored date cannot anchor "since"). Only Dan's non-merge commits
    count (v_dan_commits), consistent with the rest of the query core; releases are github_tags rows
    flagged is_release; tickets are plane_tickets closed (completed_utc set) after `since`. Returns
    {"since", "commits", "commit_subjects": [str], "releases": [{"name","release_name",
    "created_utc"}], "tickets": [{"identifier","title","completed_utc"}]}.
    """
    empty = {"since": since, "commits": 0, "commit_subjects": [], "releases": [], "tickets": []}
    if not since:
        return empty
    commits = conn.execute(
        "SELECT COUNT(*) FROM v_dan_commits WHERE project_slug = ? AND authored_utc > ?",
        (slug, since),
    ).fetchone()[0]
    subjects = [
        r["subject"]
        for r in _rows(
            conn,
            "SELECT c.subject AS subject FROM commits c "
            "JOIN repos r ON r.repo_id = c.repo_id "
            "JOIN authors a ON a.email = c.author_email AND a.is_primary = 1 "
            "WHERE r.project_slug = ? AND r.is_excluded = 0 AND c.is_merge = 0 "
            "AND c.authored_utc > ? ORDER BY c.authored_utc DESC LIMIT 8",
            (slug, since),
        )
        if (r.get("subject") or "").strip()
    ]
    releases = _rows(
        conn,
        "SELECT t.name AS name, t.release_name AS release_name, t.created_utc AS created_utc "
        "FROM github_tags t JOIN repos r ON r.repo_id = t.repo_id "
        "WHERE r.project_slug = ? AND t.is_release = 1 AND t.created_utc > ? "
        "ORDER BY t.created_utc DESC LIMIT 20",
        (slug, since),
    )
    tickets = _rows(
        conn,
        "SELECT identifier, title, completed_utc FROM plane_tickets "
        "WHERE project_slug = ? AND completed_utc IS NOT NULL AND completed_utc > ? "
        "ORDER BY completed_utc DESC LIMIT 50",
        (slug, since),
    )
    return {
        "since": since,
        "commits": commits,
        "commit_subjects": subjects,
        "releases": releases,
        "tickets": tickets,
    }


def project_profile(conn: sqlite3.Connection, slug: str) -> dict | None:
    """The stored baseline profile for one project (Section 9 / ticket 52, 7.4).

    Returns {"profile_md", "coverage", "generated_utc"} - coverage_json parsed back into a dict
    (or None if it is absent/unparseable) - or None when the project has no project_profiles row
    yet. worklog.profile.refresh_all writes these at the end of a harvest for any project whose
    corpus_fingerprint changed; report.build_slice and web.py's GET /api/project/{slug}/profile
    both read through here so the profile has a single accessor.
    """
    rows = _rows(
        conn,
        "SELECT profile_md, coverage_json, generated_utc FROM project_profiles "
        "WHERE project_slug = ?",
        (slug,),
    )
    if not rows:
        return None
    r = rows[0]
    try:
        coverage = json.loads(r["coverage_json"]) if r["coverage_json"] else None
    except (ValueError, TypeError):
        coverage = None
    return {
        "profile_md": r["profile_md"],
        "coverage": coverage,
        "generated_utc": r["generated_utc"],
    }


def resolve_projects(
    conn: sqlite3.Connection,
    group: str | None = None,
    projects: list[str] | None = None,
    family: str | None = None,
) -> list[str]:
    """Shared project-set selector: resolve ONE axis to an ordered, de-duped slug list.

    Exactly one of `group`/`projects`/`family` may be non-None; more than one raises
    ValueError. With all three None, returns ALL project_slugs (ORDER BY project_slug) -
    the "all projects" case the H1 report uses. Bad input raises plain ValueError so
    web.py's global handler maps it to HTTP 400 (the module-wide convention).

    - group: that group's members in ordinal order (report_groups). Unknown group -> ValueError.
    - projects: validate each slug against the projects table; unknown slug -> ValueError.
      De-duped preserving first-seen order.
    - family: projects WHERE family=? ORDER BY project_slug. No matches -> ValueError.
    """
    provided = [x for x in (group, projects, family) if x is not None]
    if len(provided) > 1:
        raise ValueError("specify only one of group, projects, family")

    if group is not None:
        members = [
            r["project_slug"]
            for r in _rows(
                conn,
                "SELECT project_slug FROM report_groups WHERE group_slug = ? ORDER BY ordinal",
                (group,),
            )
        ]
        if not members:
            raise ValueError(f"unknown group: {group!r}")
        return members

    if projects is not None:
        known = {
            r["project_slug"] for r in _rows(conn, "SELECT project_slug FROM projects")
        }
        out: list[str] = []
        seen: set[str] = set()
        for slug in projects:
            if slug not in known:
                raise ValueError(f"unknown project: {slug!r}")
            if slug not in seen:
                seen.add(slug)
                out.append(slug)
        return out

    if family is not None:
        members = [
            r["project_slug"]
            for r in _rows(
                conn,
                "SELECT project_slug FROM projects WHERE family = ? ORDER BY project_slug",
                (family,),
            )
        ]
        if not members:
            raise ValueError(f"unknown family: {family!r}")
        return members

    return [
        r["project_slug"]
        for r in _rows(conn, "SELECT project_slug FROM projects ORDER BY project_slug")
    ]
