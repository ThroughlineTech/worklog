"""Report slice assembler (docs/WORKFLOW.md Section 6, ticket 6.8).

`build_slice` is the single entry point that pulls EVERYTHING for one selection into one
structured bundle the report AGENT step (ticket 6.9) consumes. This module is PURE DATA
ASSEMBLY: no LLM, no HTTP, no formatting for a terminal. It reuses the query core
(worklog/query.py) for every DETERMINISTIC NUMBER so the report's hours/commits/active-days
match the CLI and web exactly - it adds NO duplicate SQL for those numbers:

  - hours:        query.hours_window(conn, since, until, projects=resolved) (the whole bundle
                  is embedded under "hours"; the by_project split feeds per-project + cross-ref).
  - timeline:     query.timeline(conn, since, until) FILTERED to the resolved slugs.
  - cooccurrence: query.simultaneous(conn, since, until)["cooccurrence"] filtered to pairs
                  both endpoints of which are in the resolved set.
  - headline:     commits = SUM of the filtered timeline rows' commit counts; active_days =
                  the number of DISTINCT day buckets among those rows; hours = hours_window's
                  total. No second hours/commits model is derived here.
  - selection:    query.resolve_projects(conn, group=, projects=, family=) - exactly one axis,
                  all-None -> all slugs, unknown -> ValueError (web.py maps it to HTTP 400).

The CORPUS TEXT (commit bodies, repo_files content, ticket descriptions + comments, PR/issue
bodies, tags/releases) has no existing query-core function, so this module SELECTs it directly
(new SELECTs for corpus are fine - they are text, not the protected numbers). Corpus is
RANKED, never truncated here: commits most-recent-first, repo_files docs -> manifests ->
source, so the agent step (6.9) can take top-N meaningfully. Each project also carries a cheap
size estimate (total corpus chars + est_tokens ~= chars // 4) so 6.9 knows what to truncate.

A SINGLE-PROJECT slice is just build_slice(conn, since, until, projects=[slug]) - resolve_projects
collapses that to one slug, so 6.9 can map over projects with no special parameter.

ASCII only. Only NON-EXCLUDED repos contribute repo_files/prs/issues/tags/dirs/languages
(consistent with v_dan_commits' is_excluded=0 hygiene).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import query
from .query import _rows

# Manifest / build / config filenames + extensions, used ONLY to RANK repo_files between docs
# and source (docs -> manifests/config -> source). This is a presentation ranking for the
# report corpus, NOT a storage classification: the harvester stores only is_doc + lang (see
# harvest_git_mirror.classify_file), so the manifest tier is recomputed here from the path.
_MANIFEST_EXTS = {".toml", ".yml", ".yaml", ".json", ".xml", ".ini", ".cfg", ".gradle", ".csproj"}
_MANIFEST_FILENAMES = {
    "dockerfile", "makefile", "gnumakefile", "rakefile", "gemfile", "procfile",
    "go.mod", "package.swift", "cmakelists.txt", "requirements.txt",
    "package.json", "pyproject.toml", "setup.py", "setup.cfg", "cargo.toml",
    "pom.xml", "build.gradle", "build.gradle.kts", "composer.json",
}


def _repo_file_rank(path: str, is_doc) -> int:
    """Sort tier for a repo_files row: 0=doc, 1=manifest/config, 2=source.

    docs first (highest narrative value), then manifests/config (project shape), then source.
    Ties within a tier are broken by path (applied by the caller's sort key).
    """
    if is_doc:
        return 0
    base = str(path).replace("\\", "/").rsplit("/", 1)[-1].lower()
    dot = base.rfind(".")
    ext = base[dot:] if dot > 0 else ""
    if base in _MANIFEST_FILENAMES or ext in _MANIFEST_EXTS:
        return 1
    return 2


def _doc_subrank(path: str) -> int:
    """Value sub-ranking WITHIN the doc tier (_repo_file_rank == 0), lower = earlier (ticket 49).

    Before this, docs ranked alphabetically inside the tier, so AGENTS.md/CLAUDE.md (and, when
    they were still ingested, dot-dir logs) won the budget over the README and the architecture
    docs that actually describe the project. This orders by narrative value instead:

      0  README* (the front door)
      1  architecture / design / overview docs (state-of-the-system, architecture, design, overview)
      2  any other doc (a file under docs/, or a remaining .md/.rst/...)
      3  AGENTS.md / CLAUDE.md - agent OPERATING instructions, demoted below README and docs/
      4  changelog / history / releases - churn logs, last

    Kept separate from _repo_file_rank so that helper's 0/1/2 contract is untouched. Case-
    insensitive basename tests; the exact boundaries are a judgment call (see the ticket).
    """
    p = str(path).replace("\\", "/").lower()
    base = p.rsplit("/", 1)[-1]
    if base.startswith("readme"):
        return 0
    if base in ("agents.md", "claude.md"):
        return 3
    if any(k in base for k in ("changelog", "history", "releases")):
        return 4
    if any(k in p for k in ("state-of-the-system", "architecture", "design", "overview")):
        return 1
    return 2


def _in_clause(ids) -> str:
    """A parameterized SQL IN list for `ids` - '(?,?,...)' with one placeholder per id."""
    return "(" + ",".join("?" for _ in ids) + ")"


def _date_clauses(prefix: str, since: str | None, until: str | None) -> tuple[list[str], list]:
    """Shared authored_date_local BETWEEN-window clause/params (prefix e.g. 'd.' or '')."""
    clauses: list[str] = []
    params: list = []
    if since:
        clauses.append(f"{prefix}authored_date_local >= ?")
        params.append(since)
    if until:
        clauses.append(f"{prefix}authored_date_local <= ?")
        params.append(until)
    return clauses, params


# --------------------------------------------------------------- per-project corpus pullers


def _project_repos(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """Every repo mapped to this project (excluded flag carried, so callers can filter)."""
    return _rows(
        conn,
        "SELECT repo_id, canonical_name, github_full_name, primary_language, is_excluded "
        "FROM repos WHERE project_slug = ? ORDER BY repo_id",
        (slug,),
    )


def _project_commits(conn: sqlite3.Connection, slug: str, since, until) -> list[dict]:
    """Windowed Dan commits for one project, subject + body, most-recent-first.

    Same v_dan_commits JOIN commits pattern query.search()/query._author_base_sql use to reach
    subject/body (the view carries neither) - so this only surfaces credited, non-merge,
    non-excluded-repo commits, consistent with the rest of the core.
    """
    date_clauses, params = _date_clauses("d.", since, until)
    where = " AND ".join(["d.project_slug = ?", *date_clauses])
    return _rows(
        conn,
        "SELECT d.sha, d.authored_date_local, c.subject, c.body "
        "FROM v_dan_commits d JOIN commits c ON c.sha = d.sha "
        f"WHERE {where} ORDER BY d.authored_utc DESC, d.sha",
        (slug, *params),
    )


def _repo_commit_counts(conn: sqlite3.Connection, repo_ids: list[str]) -> dict:
    """{repo_id: primary-author commit count} for `repo_ids`, defaulting absent repos to 0.

    Reuses v_dan_commits (credited, non-merge, non-excluded commits, carrying repo_id), so this
    matches the same "Dan's work" definition the rest of the core uses. Used to break cross-remote
    file conflicts toward the remote where Dan actually did the work (see _project_repo_files).
    """
    counts = {rid: 0 for rid in repo_ids}
    for r in _rows(
        conn,
        "SELECT repo_id, COUNT(*) AS n FROM v_dan_commits "
        "WHERE repo_id IN " + _in_clause(repo_ids) + " GROUP BY repo_id",
        tuple(repo_ids),
    ):
        counts[r["repo_id"]] = r["n"]
    return counts


def _project_repo_files(conn: sqlite3.Connection, repo_ids: list[str]) -> list[dict]:
    """repo_files for the project's non-excluded repos, deduped across remotes then ranked.

    A project can map to two remotes of the SAME repo (e.g. tradetrack2 = collaborator-gh +
    danrichardson clones), so the same path is stored under two repo_ids and would otherwise
    appear twice, competing for the same map budget. Dedupe by path BEFORE ranking (ticket 49):
    for each path keep the row from the repo with the MOST primary-author commits, tie-broken by
    the lower repo_id. This is a single argmax over a total order, so it is order-independent
    (the result never depends on DB row order); identical content collapses to one row either way,
    since a same-content duplicate carries the same bytes as whichever row wins the argmax.
    The returned rows keep the pre-dedupe shape (path/lang/is_doc/content) that build_slice stores
    and report_agent reads.
    Ranking: docs -> manifests -> source, and WITHIN docs by _doc_subrank (README -> arch/design
    -> other docs -> AGENTS/CLAUDE -> changelog), path as the final tie-break.
    """
    if not repo_ids:
        return []
    rows = _rows(
        conn,
        "SELECT repo_id, path, lang, is_doc, content FROM repo_files "
        "WHERE repo_id IN " + _in_clause(repo_ids),
        tuple(repo_ids),
    )
    counts = _repo_commit_counts(conn, repo_ids)
    # Single argmax over a total order (most primary-author commits, tie-break lower repo_id).
    # Order-independent: the winner is fixed by (count, repo_id), not by DB row order. A same-blob
    # duplicate carries identical bytes, so collapsing it to the argmax row leaves the output bytes
    # unchanged; a conflicting blob resolves to the highest-count repo regardless of insert order.
    best: dict[str, dict] = {}
    for r in rows:
        path = r["path"]
        prev = best.get(path)
        if prev is None:
            best[path] = r
            continue
        pn = counts.get(prev["repo_id"], 0)
        rn = counts.get(r["repo_id"], 0)
        if rn > pn or (rn == pn and str(r["repo_id"]) < str(prev["repo_id"])):
            best[path] = r

    deduped = [
        {"path": r["path"], "lang": r["lang"], "is_doc": r["is_doc"], "content": r["content"]}
        for r in best.values()
    ]
    deduped.sort(key=lambda r: (
        _repo_file_rank(r["path"], r["is_doc"]),
        _doc_subrank(r["path"]) if r["is_doc"] else 0,
        r["path"] or "",
    ))
    return deduped


def _project_tickets(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """plane_tickets for the project (title + 6.4 description) with each ticket's comment stream.

    Not date-filtered (matches query.project()'s ticket handling: a ticket's timestamps are a
    different axis than commit activity)."""
    tickets = _rows(
        conn,
        "SELECT id, identifier, title, description, state FROM plane_tickets "
        "WHERE project_slug = ? ORDER BY created_utc",
        (slug,),
    )
    for t in tickets:
        t["comments"] = _rows(
            conn,
            "SELECT at_utc, actor, body FROM plane_comments WHERE ticket_id = ? ORDER BY at_utc",
            (t["id"],),
        )
    return tickets


def _project_prs(conn: sqlite3.Connection, repo_ids: list[str]) -> list[dict]:
    if not repo_ids:
        return []
    return _rows(
        conn,
        "SELECT number, title, body, state FROM github_prs "
        "WHERE repo_id IN " + _in_clause(repo_ids) + " ORDER BY number",
        tuple(repo_ids),
    )


def _project_issues(conn: sqlite3.Connection, repo_ids: list[str]) -> list[dict]:
    if not repo_ids:
        return []
    return _rows(
        conn,
        "SELECT number, title, body, state FROM github_issues "
        "WHERE repo_id IN " + _in_clause(repo_ids) + " ORDER BY number",
        tuple(repo_ids),
    )


def _project_tags(conn: sqlite3.Connection, repo_ids: list[str]) -> list[dict]:
    if not repo_ids:
        return []
    return _rows(
        conn,
        "SELECT name, is_release, release_name, release_body FROM github_tags "
        "WHERE repo_id IN " + _in_clause(repo_ids) + " ORDER BY created_utc, name",
        tuple(repo_ids),
    )


def _project_machines(conn: sqlite3.Connection, slug: str, since, until) -> list[str]:
    """Distinct machines this project's windowed Dan commits were seen on (provenance signal)."""
    date_clauses, params = _date_clauses("d.", since, until)
    where = " AND ".join(["d.project_slug = ?", *date_clauses])
    return sorted(
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT cm.machine FROM commit_machines cm "
            "JOIN v_dan_commits d ON d.sha = cm.sha "
            f"WHERE {where}",
            (slug, *params),
        ).fetchall()
    )


def _project_meta(conn: sqlite3.Connection, slug: str) -> dict:
    """projects-table metadata for one slug (display_name/domain/status/family/description).

    A slug present in report_groups but absent from projects (possible for a group axis) yields
    a stub with display_name defaulted to the slug and the rest None, rather than raising.
    """
    rows = _rows(
        conn,
        "SELECT display_name, domain, status, family, description "
        "FROM projects WHERE project_slug = ?",
        (slug,),
    )
    if rows:
        m = rows[0]
        m["display_name"] = m.get("display_name") or slug
        return m
    return {"display_name": slug, "domain": None, "status": None, "family": None, "description": None}


def _corpus_chars(commits, repo_files, tickets, prs, issues) -> int:
    """Cheap size proxy: total chars of the project's corpus text (per the ticket's list -
    commit bodies + repo_files content + ticket descriptions + comments + PR/issue bodies)."""
    total = 0
    for c in commits:
        total += len(c.get("body") or "")
    for f in repo_files:
        total += len(f.get("content") or "")
    for t in tickets:
        total += len(t.get("description") or "")
        for cm in t.get("comments", []):
            total += len(cm.get("body") or "")
    for p in prs:
        total += len(p.get("body") or "")
    for i in issues:
        total += len(i.get("body") or "")
    return total


# -------------------------------------------------- windowed evolution section (ticket 53, 7.5)
#
# The "how they evolve" half of ticket 47: a per-project, per-window view of what CHANGED, built
# from the repo_file_versions INDEX (doc/manifest version history) plus commit_files churn and the
# ticket/PR/tag activity in the window. On-demand diffs for the top-churn docs are derived here at
# CALL TIME from the bare mirrors (git diff of two indexed blob shas) - NO diff/patch text is ever
# stored in SQLite, and report time stays DB reads + LOCAL git (no SSH/network). Every piece is
# BOUNDED (list caps + a diff char cap) and BEST-EFFORT (a missing mirror / git failure / a
# local-only repo degrades to snapshot-only and NEVER raises out of build_slice).

_EVOLUTION_CHANGED_FILES = 25   # top changed doc/manifest paths (ranked by windowed churn)
_EVOLUTION_DIFFS = 3            # on-demand mirror diffs for the top-churn few
_EVOLUTION_AREAS = 8            # churn-by-area rows (dir + lang) surfaced
_EVOLUTION_LIST = 25           # tickets_completed / prs_merged / tags_released caps
_EVOLUTION_DIFF_CHARS = 2000    # per-diff (or new-file head) char cap


def _version_blob(conn, repo_id, path, *, before=None, upto=None) -> str | None:
    """Newest indexed blob_sha for (repo_id, path) whose authored DATE is < `before` (baseline
    entering a window) or <= `upto` (latest in a window). Comparison is on the UTC date prefix
    (substr(authored_utc,1,10)) so a boundary day is not lost to timestamp ordering."""
    clauses = ["repo_id = ?", "path = ?"]
    params: list = [repo_id, path]
    if before:
        clauses.append("substr(authored_utc, 1, 10) < ?")
        params.append(before)
    if upto:
        clauses.append("substr(authored_utc, 1, 10) <= ?")
        params.append(upto)
    row = conn.execute(
        "SELECT blob_sha FROM repo_file_versions WHERE " + " AND ".join(clauses)
        + " ORDER BY authored_utc DESC, blob_sha LIMIT 1",
        tuple(params),
    ).fetchone()
    return row[0] if row else None


def _evolution_changed_files(conn, repo_ids, since, until) -> list[dict]:
    """The doc/manifest paths with >=1 indexed version in [since, until], ranked by windowed churn.

    Groups repo_file_versions by (repo_id, path) over the window (UTC date prefix guards the
    boundary), then ranks by the sum of commit_files insertions+deletions for that (repo_id, path)
    over the same window (joined by sha through commits, windowed on authored_date_local). Returns
    the top _EVOLUTION_CHANGED_FILES {repo_id, path, version_count, first/last authored_utc, churn}.
    """
    if not repo_ids:
        return []
    clauses = ["repo_id IN " + _in_clause(repo_ids)]
    params: list = list(repo_ids)
    if since:
        clauses.append("substr(authored_utc, 1, 10) >= ?")
        params.append(since)
    if until:
        clauses.append("substr(authored_utc, 1, 10) <= ?")
        params.append(until)
    changed = _rows(
        conn,
        "SELECT repo_id, path, COUNT(*) AS version_count, "
        "MIN(authored_utc) AS first_authored_utc, MAX(authored_utc) AS last_authored_utc "
        "FROM repo_file_versions WHERE " + " AND ".join(clauses)
        + " GROUP BY repo_id, path",
        tuple(params),
    )
    if not changed:
        return []

    # Windowed per-(repo_id, path) churn from commit_files (joined via commits by sha). commits
    # (not v_dan_commits) is fine here - these are the project's own non-excluded repos.
    churn: dict = {}
    cf_clauses = ["c.repo_id IN " + _in_clause(repo_ids)]
    cf_params: list = list(repo_ids)
    dcl, dparams = _date_clauses("c.", since, until)
    cf_clauses += dcl
    cf_params += dparams
    for r in _rows(
        conn,
        "SELECT c.repo_id AS repo_id, cf.path AS path, "
        "COALESCE(SUM(cf.insertions), 0) + COALESCE(SUM(cf.deletions), 0) AS churn "
        "FROM commit_files cf JOIN commits c ON c.sha = cf.sha "
        "WHERE " + " AND ".join(cf_clauses) + " GROUP BY c.repo_id, cf.path",
        tuple(cf_params),
    ):
        churn[(r["repo_id"], r["path"])] = r["churn"]

    for cf in changed:
        cf["churn"] = churn.get((cf["repo_id"], cf["path"]), 0)
    changed.sort(key=lambda cf: (-(cf["churn"] or 0), cf["path"] or ""))
    return changed[:_EVOLUTION_CHANGED_FILES]


def _evolution_diffs(conn, changed_top, ghmap, since, until, *, mirrors_root) -> list[dict]:
    """On-demand, bounded diff summaries for the top-churn changed docs, derived at CALL TIME from
    the bare mirrors. For each path: baseline = newest version whose date < since (state entering
    the window), latest = newest version whose date <= until. If both exist and differ, run
    `git diff <baseline_blob> <latest_blob>` against the mirror and keep a char-bounded head; if
    there is no baseline, the file is new in the window (optionally the bounded head of its latest
    blob). BEST-EFFORT: mirrors_root None / NULL github_full_name (local-only) / missing mirror /
    git failure -> the entry is 'skipped' with a reason. NEVER stores diff text; NEVER raises."""
    from . import harvest_git_mirror as gm  # local import: breaks the report<->gm import cycle

    diffs: list[dict] = []
    for cf in changed_top[:_EVOLUTION_DIFFS]:
        repo_id = cf["repo_id"]
        path = cf["path"]
        entry = {"repo_id": repo_id, "path": path, "kind": "skipped",
                 "summary": "", "reason": None}
        ghfull = ghmap.get(repo_id)
        if mirrors_root is None:
            entry["reason"] = "mirrors_root not supplied (snapshot-only)"
        elif not ghfull:
            entry["reason"] = "local-only repo (no mirror, snapshot-only)"
        else:
            mirror_dir = Path(mirrors_root) / f"{ghfull}.git"
            if not mirror_dir.exists():
                entry["reason"] = "mirror dir missing (snapshot-only)"
            else:
                baseline = _version_blob(conn, repo_id, path, before=since) if since else None
                latest = _version_blob(conn, repo_id, path, upto=until)
                try:
                    if baseline and latest and baseline != latest:
                        text = gm._run_git(["diff", baseline, latest], cwd=mirror_dir)
                        entry["kind"] = "diff"
                        entry["summary"] = text[:_EVOLUTION_DIFF_CHARS]
                    elif latest and not baseline:
                        entry["kind"] = "new"
                        entry["reason"] = "new in window"
                        raw = gm._cat_blob(mirror_dir, latest)
                        if raw is not None:
                            entry["summary"] = raw.decode("utf-8", "replace")[:_EVOLUTION_DIFF_CHARS]
                    else:
                        entry["reason"] = "no derivable diff in window"
                except Exception as e:  # noqa: BLE001 - diff is best-effort, never fatal
                    entry["reason"] = f"git diff failed: {e}"
        diffs.append(entry)
    return diffs


def _evolution_window_list(conn, sql, params) -> list[dict]:
    """Small helper: run a windowed activity SELECT and cap it to _EVOLUTION_LIST rows."""
    return _rows(conn, sql, params)[:_EVOLUTION_LIST]


def _project_evolution(conn, slug, repo_rows, since, until, *, mirrors_root) -> dict:
    """Windowed per-project 'what changed in this period' section (ticket 53, 7.5).

    Assembles: changed_files (doc/manifest version history in window, churn-ranked), on-demand
    diffs for the top few (best-effort mirror diffs, NO stored text), churn-by-area (dir + lang),
    tickets_completed, prs_merged, tags_released, and a local_only flag. Bounded throughout.
    NEVER raises - any failure degrades to a snapshot-only section, so build_slice cannot break on
    a missing mirror / git failure / local-only repo."""
    active = [r for r in repo_rows if not r["is_excluded"]]
    repo_ids = [r["repo_id"] for r in active]
    ghmap = {r["repo_id"]: r["github_full_name"] for r in active}
    local_only = any(not r["github_full_name"] for r in active)

    section: dict = {
        "changed_files": [], "diffs": [], "churn_by_area_dir": [], "churn_by_area_lang": [],
        "tickets_completed": [], "prs_merged": [], "tags_released": [], "local_only": local_only,
    }
    try:
        changed = _evolution_changed_files(conn, repo_ids, since, until)
        section["changed_files"] = changed
        section["diffs"] = _evolution_diffs(
            conn, changed, ghmap, since, until, mirrors_root=mirrors_root
        )

        section["churn_by_area_dir"] = query.churn_by_area(
            conn, since, until, projects=[slug], by="dir")[:_EVOLUTION_AREAS]
        section["churn_by_area_lang"] = query.churn_by_area(
            conn, since, until, projects=[slug], by="lang")[:_EVOLUTION_AREAS]

        tc_clauses = ["project_slug = ?", "completed_utc IS NOT NULL"]
        tc_params: list = [slug]
        if since:
            tc_clauses.append("substr(completed_utc, 1, 10) >= ?")
            tc_params.append(since)
        if until:
            tc_clauses.append("substr(completed_utc, 1, 10) <= ?")
            tc_params.append(until)
        section["tickets_completed"] = _evolution_window_list(
            conn,
            "SELECT identifier, title, completed_utc FROM plane_tickets WHERE "
            + " AND ".join(tc_clauses) + " ORDER BY completed_utc",
            tuple(tc_params),
        )

        if repo_ids:
            pr_clauses = ["repo_id IN " + _in_clause(repo_ids), "merged_utc IS NOT NULL"]
            pr_params: list = list(repo_ids)
            if since:
                pr_clauses.append("substr(merged_utc, 1, 10) >= ?")
                pr_params.append(since)
            if until:
                pr_clauses.append("substr(merged_utc, 1, 10) <= ?")
                pr_params.append(until)
            section["prs_merged"] = _evolution_window_list(
                conn,
                "SELECT number, title, merged_utc FROM github_prs WHERE "
                + " AND ".join(pr_clauses) + " ORDER BY merged_utc",
                tuple(pr_params),
            )

            tg_clauses = ["repo_id IN " + _in_clause(repo_ids), "is_release = 1"]
            tg_params: list = list(repo_ids)
            if since:
                tg_clauses.append("substr(created_utc, 1, 10) >= ?")
                tg_params.append(since)
            if until:
                tg_clauses.append("substr(created_utc, 1, 10) <= ?")
                tg_params.append(until)
            section["tags_released"] = _evolution_window_list(
                conn,
                "SELECT name, release_name, created_utc FROM github_tags WHERE "
                + " AND ".join(tg_clauses) + " ORDER BY created_utc, name",
                tuple(tg_params),
            )
    except Exception:  # noqa: BLE001 - the evolution section is additive and best-effort
        return section
    return section


# ------------------------------------------------------------------------------ build_slice


def build_slice(
    conn: sqlite3.Connection,
    since: str | None = None,
    until: str | None = None,
    group: str | None = None,
    projects: list[str] | None = None,
    family: str | None = None,
    mirrors_root: str | None = None,
) -> dict:
    """Assemble the full report slice for one selection over [since, until].

    Resolves the selection (exactly one of group/projects/family, or all-None => all projects)
    via query.resolve_projects, then bundles the deterministic numbers (reused from the query
    core - hours/timeline/cooccurrence/headline) with the ranked corpus text per project and a
    cross-reference index. Returns the dict documented in the module docstring / ticket 6.8.

    Propagates plain ValueError for an unknown/over-specified selection (resolve_projects) or a
    since>until window (hours_window); web.py maps both to HTTP 400.

    `mirrors_root` (optional, ticket 53, 7.5): when supplied, the per-project "evolution" section's
    on-demand diffs are derived at CALL TIME from the bare mirrors under this root (LOCAL git, no
    network, NO diff text stored). When None (the default, and what web.py passes today), the
    evolution section is SNAPSHOT-ONLY: changed-file version history + churn/tickets/PRs/tags from
    the DB, with the diffs skipped. A missing mirror / git failure / local-only repo NEVER raises -
    the section degrades to snapshot-only. This parameter changes NO deterministic number.
    """
    resolved = query.resolve_projects(conn, group=group, projects=projects, family=family)
    resolved_set = set(resolved)

    # ---- deterministic numbers: reuse the query core, add no duplicate SQL for the numbers ----
    hours_bundle = query.hours_window(conn, since, until, projects=resolved)
    hours_by_project = {p["project_slug"]: p["hours"] for p in hours_bundle["by_project"]}

    timeline_rows = [
        r for r in query.timeline(conn, since, until) if r["project_slug"] in resolved_set
    ]
    cooccurrence = [
        c
        for c in query.simultaneous(conn, since=since, until=until)["cooccurrence"]
        if c["project_a"] in resolved_set and c["project_b"] in resolved_set
    ]

    headline = {
        "commits": sum(r["commits"] for r in timeline_rows),
        "active_days": len({r["bucket"] for r in timeline_rows}),
        "hours": hours_bundle["total"],
    }

    # ---- per project: corpus text + metadata + size estimate; plus the cross-ref index ----
    projects_out: list[dict] = []
    cross_reference: list[dict] = []
    for slug in resolved:
        meta = _project_meta(conn, slug)
        repos = _project_repos(conn, slug)
        active_repo_ids = [r["repo_id"] for r in repos if not r["is_excluded"]]
        dirs = [
            (r["canonical_name"] or r["github_full_name"] or r["repo_id"])
            for r in repos
            if not r["is_excluded"]
        ]
        languages = sorted(
            {r["primary_language"] for r in repos if not r["is_excluded"] and r["primary_language"]}
        )
        proj_hours = hours_by_project.get(slug, 0.0)

        commits = _project_commits(conn, slug, since, until)
        repo_files = _project_repo_files(conn, active_repo_ids)
        tickets = _project_tickets(conn, slug)
        prs = _project_prs(conn, active_repo_ids)
        issues = _project_issues(conn, active_repo_ids)
        tags = _project_tags(conn, active_repo_ids)
        machines = _project_machines(conn, slug, since, until)

        chars = _corpus_chars(commits, repo_files, tickets, prs, issues)

        projects_out.append(
            {
                "project_slug": slug,
                "display_name": meta["display_name"],
                "domain": meta["domain"],
                "status": meta["status"],
                "family": meta["family"],
                "description": meta["description"],
                "hours": proj_hours,
                "commits": commits,
                "repo_files": repo_files,
                "tickets": tickets,
                "prs": prs,
                "issues": issues,
                "tags": tags,
                "machines": machines,
                "languages": languages,
                "profile": query.project_profile(conn, slug),  # ticket 52 (7.4): None when absent
                # ticket 53 (7.5): windowed "what changed" section; on-demand diffs only when
                # mirrors_root is supplied, else snapshot-only. Best-effort - never raises.
                "evolution": _project_evolution(
                    conn, slug, repos, since, until, mirrors_root=mirrors_root
                ),
                "size": {"chars": chars, "est_tokens": chars // 4},
            }
        )
        cross_reference.append(
            {
                "project_slug": slug,
                "display_name": meta["display_name"],
                "status": meta["status"],
                "domain": meta["domain"],
                "dirs": dirs,
                "hours": proj_hours,
            }
        )

    return {
        "since": since,
        "until": until,
        "selection": {"group": group, "projects": projects, "family": family, "resolved": resolved},
        "headline": headline,
        "hours": hours_bundle,
        "timeline": timeline_rows,
        "cooccurrence": cooccurrence,
        "cross_reference": cross_reference,
        "projects": projects_out,
    }
