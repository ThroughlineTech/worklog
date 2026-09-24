"""Report agent - map/reduce a report slice into a marketing-skewed markdown report (ticket 6.9).

`worklog.report.build_slice` (6.8) assembles one selection into a structured bundle: the
DETERMINISTIC NUMBERS (hours by month + cumulative, per-project hours, headline commits/active
days, the cross-reference index) plus a ranked per-project text CORPUS (docs, manifests, commit
subjects/bodies, tickets, PRs). This module turns that bundle into the portfolio report Dan
briefed - "a source for a company website + LinkedIn overhaul, personal-marketing-skewed but
informational" - in the reference doc's shape: executive summary, effort and hours,
month-by-month timeline, per-project deep dives, and a cross-reference index.

The CRITICAL split from a naive "ask the model to write the whole thing":

  - EVERY HARD NUMBER is rendered DETERMINISTICALLY from the slice (render_deterministic), never
    by the model. Hours per month + cumulative, the hours x project x month matrix, per-project
    commit/active-day counts, and the cross-reference table are all spot-checkable against the
    slice. The model NEVER invents a number.
  - The model writes ONLY narrative + per-project technical/feature prose, grounded ONLY in the
    provided corpus, via a MAP (one dispatch per project) + REDUCE (one assembly dispatch) over
    the api-router generation tier captured from worklog.toml at startup (balanced by default).

Transport is reused wholesale from worklog.narration (the Anthropic-shaped api-router: POST
`/v1/chat`, `x-api-key` header, a capability `tier` instead of a raw `model`, NO
`anthropic-version` - a hard 400 there). Graceful degradation is the invariant, exactly as in
narration: a missing/unreachable/malformed router NEVER raises - each failed dispatch simply
yields no prose for that piece, and render_deterministic is the fallback document. `narrated`
reports whether any AI prose actually made it in.

This module is PURE over the slice by default: no DB, no SQL, no HTTP except the injected/
narration fetch. Ticket 45 adds ONE optional impurity: generate_report(conn=...) takes a sqlite3
connection and fronts every dispatch with the report_cache table (migration 0006) - responses
keyed by sha256 over (system prompt + "\x00" + user content), so a repeat run over an unchanged
corpus replays the cached prose verbatim and makes zero api-router calls, while ANY corpus/
window/selection/budget/prompt change flips the key and re-dispatches. conn=None (the default)
is byte-identical to the pre-45 pure path. Cache reads/writes share the file's never-raises
discipline: any cache failure (missing table, closed conn) degrades to uncached dispatch.
ASCII only.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import urllib.error
from datetime import datetime, timezone

from . import config
from . import narration
from . import secrets as secretsmod
from . import store

_log = logging.getLogger(__name__)

DEFAULT_REPORT_MAX_TOKENS = 4096
DEFAULT_PROJECT_CHAR_BUDGET = 8000
DEFAULT_TIMEOUT = 60.0

# Per-project MAP corpus budget cost model (ticket 49). Instead of a flat per-project cap, a
# fixed pool of characters is split across the projects in the SELECTION: total // n, clamped to
# [floor, cap]. A single-project deep dive therefore gets the whole pool (up to ~128 KB ~= 32k
# tokens of corpus), while a large portfolio selection settles back at the 8000-char floor
# (today's flat number). All three bounds are config-overridable via the config table
# (report.char_budget_total / _min / _max) with these CODE defaults, so no DB seeding is needed;
# a bad/non-int config value falls back per key (see _config_int). Worked points: n=1 -> 131072
# (cap); n=16 -> 8192; n>=17 -> the 8000 floor. Explicit generate_report(project_char_budget=...)
# still overrides all of this (preserves the tests' fixed-budget assertions).
_CHAR_BUDGET_TOTAL_DEFAULT = 131072
_CHAR_BUDGET_MIN_DEFAULT = DEFAULT_PROJECT_CHAR_BUDGET  # 8000, the floor == today's flat budget
_CHAR_BUDGET_MAX_DEFAULT = 131072  # single-project cap

_USER_AGENT = "worklog-report/1.0"
# Cap the assembled REDUCE payload so a portfolio-wide report (many projects, long per-project
# prose) can't produce an unbounded request body.
_MAX_REDUCE_CHARS = 32000

# Prompt text tuned per ticket 44 against the target-voice reference (Dan's portfolio/timeline
# source doc): each deep dive is a positioning line + short lead paragraph + bolded feature
# bullets + a Stack line; the report top is exec summary / month narrative / theme rollups in
# the same register - an engineer describing real work, marketing-usable but never ad copy.
# The guards (model states no effort figures at all, tech only from the corpus, banned cliche
# list) back the deterministic-numbers invariant: every hard number in the stitched report is
# rendered from the slice by the _render_* helpers, never carried by the model.

_MAP_SYSTEM = (
    "You write ONE project's deep-dive section for a software consultant's portfolio - source "
    "material for a company website and LinkedIn overhaul. Marketing-skewed but strictly "
    "factual, in the register of an engineer describing real work, never ad copy. Ground every "
    "claim ONLY in the corpus provided (project docs, manifests, and recent commit messages); "
    "never invent features, technologies, integrations, dates, or metrics.\n"
    "Format, in order: (1) a one-sentence positioning line stating what the project IS and what "
    "problem it addresses, using the project's display name exactly as given in the header; "
    "(2) a short lead paragraph on what was built and what the work demonstrates; (3) up to "
    "six feature bullets (fewer for a thin corpus - never pad), each shaped as: bold feature "
    "name, a dash, then the concrete mechanisms and technologies and the capability they "
    "expose (\"<bold name> - <mechanism> via <tech>, exposing <capability>\") - name the "
    "actual mechanisms from the corpus, not categories, and vary the sentence shapes so "
    "bullets do not read as one template; (4) a final line starting bold \"**Stack:**\" "
    "listing only the languages, frameworks, and services evidenced in the corpus or the "
    "metadata header.\n"
    "Voice: plain declarative sentences, concrete verbs, technical specifics over adjectives. "
    "If the corpus mentions other projects in this portfolio, refer to them by the names the "
    "corpus uses for them so sections cross-reference cleanly. Honest register: if the corpus "
    "shows work was "
    "paused, rewritten, or mothballed, say so plainly - it reads as judgment, not failure.\n"
    "Hard rules: NEVER state hours, commit counts, or active-day counts - those are rendered "
    "separately from exact data; state any other number only if it appears verbatim in the "
    "corpus. No vague filler such as \"various improvements\", \"numerous features\", or \"a "
    "wide range of\". Banned words: cutting-edge, seamless, seamlessly, robust, leverage, "
    "leveraging, state-of-the-art, innovative, game-changing, world-class, best-in-class, "
    "revolutionary, passionate, synergy. Return markdown PROSE only: no headings of any level "
    "and no tables (bold lead-ins and bullets are fine)."
)

_REDUCE_SYSTEM = (
    "You assemble the narrative top of a software consultant's portfolio report from "
    "deterministic figures and already-drafted per-project write-ups - source material for a "
    "company website and LinkedIn overhaul. Marketing-skewed but strictly factual, in the "
    "register of an engineer summarizing real work: confident and concrete, never ad copy.\n"
    "Write exactly three parts, each under a markdown H2 heading:\n"
    "\"## Executive Summary\" - open with one or two sentences positioning the whole body of "
    "work (what was built, over what span, and what it demonstrates - e.g. end-to-end delivery, "
    "breadth of platforms, shipped products); then cluster the projects into a few coherent "
    "groups and characterize each group in a sentence or two. It should read well pasted "
    "straight into a website About page.\n"
    "\"## Month-by-Month Timeline\" - one short paragraph per month in the figures, telling "
    "the arc: where the center of gravity was, what shipped or reached a milestone, what "
    "started or was paused. Bold each project's display name on first mention in a month.\n"
    "\"## Themes\" - group the work into a small number of named cross-cutting themes; for "
    "each, a short narrative of how its projects relate and how the work progressed across "
    "months.\n"
    "Refer to every project by its display name exactly as it appears in the write-ups so the "
    "sections cross-reference cleanly. Write in the third person about the developer's body of "
    "work; invent no name or biography.\n"
    "Hard rules: every hours figure, count, or date you state must come from the DETERMINISTIC "
    "FIGURES block exactly as written there - never invent, recompute, or round a figure, and "
    "if a number is not in that block, do not state it. Do not reproduce the tables; cite the "
    "headline numbers in prose. Mention only technologies that appear in the write-ups or "
    "figures. Honest register: paused or mothballed work belongs in the story, told plainly. "
    "No vague filler such as \"various improvements\" or \"numerous projects\". Banned words: "
    "cutting-edge, seamless, seamlessly, robust, leverage, leveraging, state-of-the-art, "
    "innovative, game-changing, world-class, best-in-class, revolutionary, passionate, "
    "synergy. Return markdown only: exactly the three H2 sections above, nothing else."
)


# --------------------------------------------------------------------- transport (reused)


def _resolve_router(apirouter_url, apirouter_key, tier, env_path):
    """Resolve (url, key, tier) from params, falling back to the hub .env for url/key.

    The generation tier comes from the startup config snapshot shared by reports, deep
    dives, and project profiles. An explicit tier argument overrides that setting. A
    missing/unreadable .env simply leaves url/key unset (dispatch then degrades to deterministic).
    """
    url = apirouter_url
    key = apirouter_key
    if url is None or key is None:
        try:
            env = secretsmod.load_env(env_path) if env_path is not None else secretsmod.load_env()
        except (OSError, ValueError):
            env = {}
        if url is None:
            url = env.get("APIROUTER_URL")
        if key is None:
            key = env.get("APIROUTER_KEY")
    return url, key, (tier if tier is not None else config.ai_settings().generation_tier)


def _dispatch(system, user_content, *, url, key, tier, fetch, timeout, max_tokens):
    """One `/v1/chat` round-trip via narration's transport; return joined text or None.

    Builds the Anthropic-shaped body ({tier, max_tokens, system, messages}) and headers
    (Content-Type/Accept/User-Agent/x-api-key, NO anthropic-version), calls `fetch or
    narration._default_fetch`, and parses with narration._extract_text. NEVER raises: any
    transport/parse failure returns None so the caller degrades to the deterministic fallback.
    """
    if not url:
        return None
    body = {
        "tier": tier,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user_content}],
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    if key:
        headers["x-api-key"] = key  # header-only auth; never logged

    fetch = fetch or narration._default_fetch
    try:
        payload = fetch(url, body, headers, timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        # Log the URL + error only - never the headers (they carry the dash_ key).
        _log.warning("report_agent: api-router call failed (%s): %s", url, e)
        return None
    text = narration._extract_text(payload)
    if text is None:
        _log.warning("report_agent: api-router returned no text content")
    return text


# ------------------------------------------------------------- response cache (ticket 45)
# The expensive part of a report run is the api-router map/reduce (one dispatch per
# project + one reduce, tens of seconds each). report_cache (migration 0006) memoizes each
# dispatch's response keyed by a content hash of the ENTIRE model input, so the key doubles as
# the invalidation mechanism: the MAP content embeds the budget-bounded corpus + project header
# and the REDUCE content embeds the deterministic figures + all map prose, so any change to
# what the model would see is automatically a miss. Deterministic sections are NEVER cached -
# _stitch always recomputes them fresh from the slice; only model PROSE is replayed.

_CACHE_MAX_ROWS = 500


def _cache_key(system: str, user_content: str) -> str:
    """sha256 hex over (system prompt + NUL + user content) - the full input of one dispatch."""
    h = hashlib.sha256()
    h.update(system.encode("utf-8"))
    h.update(b"\x00")
    h.update(user_content.encode("utf-8"))
    return h.hexdigest()


def _cache_get(conn, cache_key):
    """Return the cached response text for cache_key, or None (miss). NEVER raises: a missing
    report_cache table (db predates migration 0006), a closed conn, or any other failure is a
    miss - the caller simply dispatches as if uncached."""
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT response FROM report_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
    except Exception:  # noqa: BLE001 - cache failures must degrade to uncached, never raise
        return None
    return row[0] if row is not None else None


def _cache_put(conn, cache_key, kind, response, *, max_rows: int = _CACHE_MAX_ROWS) -> None:
    """Insert one response row, then prune the table to the newest `max_rows` rows (by
    created_utc, rowid tiebreak) so the cache cannot grow unboundedly. Callers only pass
    non-None responses - a failed/None dispatch is never cached, so a router outage cannot
    poison the cache. NEVER raises (same degradation story as _cache_get)."""
    if conn is None or response is None:
        return
    try:
        with conn:  # one transaction for insert + prune
            conn.execute(
                "INSERT OR REPLACE INTO report_cache(cache_key, kind, created_utc, response) "
                "VALUES (?,?,?,?)",
                (cache_key, kind, datetime.now(timezone.utc).isoformat(), response),
            )
            conn.execute(
                "DELETE FROM report_cache WHERE cache_key NOT IN ("
                "SELECT cache_key FROM report_cache "
                "ORDER BY created_utc DESC, rowid DESC LIMIT ?)",
                (max_rows,),
            )
    except Exception:  # noqa: BLE001 - cache failures must degrade to uncached, never raise
        pass


# ----------------------------------------------------------------- deterministic helpers


def _fmt_hours(h) -> str:
    """One-decimal hours string ('40.0'); non-numeric -> '0.0'."""
    try:
        return f"{float(h):.1f}"
    except (TypeError, ValueError):
        return "0.0"


def _slug_display_map(slice_bundle) -> dict:
    """slug -> display_name, from the cross-reference index (then projects as a backstop)."""
    m: dict = {}
    for x in slice_bundle.get("cross_reference") or []:
        m[x["project_slug"]] = x.get("display_name") or x["project_slug"]
    for p in slice_bundle.get("projects") or []:
        m.setdefault(p["project_slug"], p.get("display_name") or p["project_slug"])
    return m


def _project_headline(project) -> tuple:
    """(commit_count, active_days) for one project, straight from its slice corpus."""
    commits = project.get("commits") or []
    count = len(commits)
    days = len({c.get("authored_date_local") for c in commits if c.get("authored_date_local")})
    return count, days


def _project_oneliner(project) -> str:
    """The deterministic per-project one-liner (also the per-project fallback when no prose)."""
    slug = project.get("project_slug")
    name = project.get("display_name") or slug
    domain = project.get("domain") or "unspecified"
    status = project.get("status") or "unspecified"
    commit_count, active_days = _project_headline(project)
    hours = project.get("hours") or 0.0
    langs = ", ".join(project.get("languages") or [])
    tail = f" Languages: {langs}." if langs else ""
    return (
        f"{name} - {domain} - {status} - ~{_fmt_hours(hours)}h "
        f"({commit_count} commits, {active_days} active days).{tail}"
    )


def _render_title(slice_bundle) -> str:
    since = slice_bundle.get("since")
    until = slice_bundle.get("until")
    headline = slice_bundle.get("headline") or {}
    commits = headline.get("commits", 0)
    active_days = headline.get("active_days", 0)
    total_hours = headline.get("hours", 0.0)
    line = ""
    if since or until:
        line = f"Window: {since or 'start'} to {until or 'now'}. "
    line += (
        f"{commits} commits across {active_days} active days, "
        f"~{_fmt_hours(total_hours)} hours total."
    )
    return "# Portfolio Report\n\n" + line


def _render_exec_stub(slice_bundle) -> str:
    """Deterministic executive-summary fallback (used when REDUCE is unavailable)."""
    headline = slice_bundle.get("headline") or {}
    projects = slice_bundle.get("projects") or []
    by_project = (slice_bundle.get("hours") or {}).get("by_project") or []
    name_map = _slug_display_map(slice_bundle)
    top = [name_map.get(bp["project_slug"], bp["project_slug"]) for bp in by_project[:3]]
    commits = headline.get("commits", 0)
    active_days = headline.get("active_days", 0)
    total_hours = _fmt_hours(headline.get("hours", 0.0))
    s = (
        f"Across {len(projects)} project(s), the work spans {commits} commits over "
        f"{active_days} active days for roughly {total_hours} hours of effort."
    )
    if top:
        s += f" The largest efforts by hours were {', '.join(top)}."
    return "## Executive Summary\n\n" + s


def _render_month_stub(slice_bundle) -> str:
    """Deterministic month-by-month fallback: per-month hours + commit tallies from the slice."""
    by_month = (slice_bundle.get("hours") or {}).get("by_month") or []
    if not by_month:
        return ""
    commit_by_month: dict = {}
    for r in slice_bundle.get("timeline") or []:
        mo = (r.get("bucket") or "")[:7]
        commit_by_month[mo] = commit_by_month.get(mo, 0) + (r.get("commits") or 0)
    out = ["## Month-by-Month Timeline", ""]
    for m in by_month:
        mo = m["month"]
        out.append(f"- {mo}: ~{_fmt_hours(m.get('hours'))}h, {commit_by_month.get(mo, 0)} commits.")
    return "\n".join(out)


def _render_hours_section(slice_bundle) -> str:
    """The number-bearing effort section: total, monthly + cumulative, and the project x month
    matrix (whose Total column is the by_project rollup). Every figure is from the slice."""
    hours = slice_bundle.get("hours") or {}
    by_month = hours.get("by_month") or []
    cumulative = hours.get("cumulative") or []
    rows = hours.get("rows") or []
    by_project = hours.get("by_project") or []
    total = hours.get("total", 0.0)

    out = ["## Effort and Hours", "", f"Total estimated effort: ~{_fmt_hours(total)} hours."]

    if by_month:
        cum_map = {c["month"]: c.get("cumulative_hours", 0.0) for c in cumulative}
        out += ["", "### Monthly totals", "", "| Month | Hours | Cumulative |", "| --- | ---: | ---: |"]
        for m in by_month:
            month = m["month"]
            out.append(
                f"| {month} | {_fmt_hours(m.get('hours'))} | {_fmt_hours(cum_map.get(month, 0.0))} |"
            )

    name_map = _slug_display_map(slice_bundle)
    months = [m["month"] for m in by_month]
    proj_order = (
        [bp["project_slug"] for bp in by_project]
        if by_project
        else [p["project_slug"] for p in (slice_bundle.get("projects") or [])]
    )
    if months and proj_order:
        cell = {(r["project_slug"], r["month"]): r.get("hours", 0.0) for r in rows}
        proj_total = {bp["project_slug"]: bp.get("hours", 0.0) for bp in by_project}
        out += ["", "### Hours by project and month", ""]
        out.append("| Project | " + " | ".join(months) + " | Total |")
        out.append("| --- | " + " | ".join("---:" for _ in months) + " | ---: |")
        for slug in proj_order:
            disp = name_map.get(slug, slug)
            cells = [_fmt_hours(cell.get((slug, mo), 0.0)) for mo in months]
            out.append(f"| {disp} | " + " | ".join(cells) + f" | {_fmt_hours(proj_total.get(slug, 0.0))} |")
    return "\n".join(out)


def _render_cross_reference(slice_bundle) -> str:
    """The deterministic cross-reference index TABLE (cross-ref name/id, dirs, status, hrs, domain)."""
    xref = slice_bundle.get("cross_reference") or []
    if not xref:
        return ""
    out = [
        "## Cross-Reference Index",
        "",
        "| Cross-Ref | Directories | Status | ~Hours | Domain |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for x in xref:
        slug = x.get("project_slug")
        name = x.get("display_name") or slug
        dirs = ", ".join(x.get("dirs") or []) or "-"
        status = x.get("status") or "-"
        domain = x.get("domain") or "-"
        out.append(f"| {name} ({slug}) | {dirs} | {status} | {_fmt_hours(x.get('hours'))} | {domain} |")
    return "\n".join(out)


def _render_project_dives(slice_bundle, project_prose) -> str:
    """Per-project deep dives: each project's deterministic one-liner heading, then its MAP prose
    (falling back to the one-liner standing alone when no prose was produced)."""
    projects = slice_bundle.get("projects") or []
    if not projects:
        return ""
    out = ["## Per-Project Deep Dives", ""]
    for p in projects:
        slug = p.get("project_slug")
        name = p.get("display_name") or slug
        out += [f"### {name}", "", "_" + _project_oneliner(p) + "_"]
        prose = project_prose.get(slug)
        if prose:
            out += ["", prose.strip()]
        out.append("")
    return "\n".join(out).rstrip()


def _stitch(slice_bundle, project_prose, reduce_prose) -> str:
    """Assemble the final markdown from the deterministic sections plus whatever AI prose exists.

    Order: title -> executive summary + month narrative (REDUCE prose, else deterministic stubs)
    -> deterministic hours section -> per-project deep dives (MAP prose under each one-liner)
    -> deterministic cross-reference index. render_deterministic() is exactly this with no prose.
    """
    parts = [_render_title(slice_bundle)]
    if reduce_prose:
        parts.append(reduce_prose.strip())
    else:
        parts.append(_render_exec_stub(slice_bundle))
        parts.append(_render_month_stub(slice_bundle))
    parts.append(_render_hours_section(slice_bundle))
    parts.append(_render_project_dives(slice_bundle, project_prose))
    parts.append(_render_cross_reference(slice_bundle))
    return "\n\n".join(p for p in parts if p)


def render_deterministic(slice_bundle) -> str:
    """Build the number-bearing markdown report PURELY from the slice - no model, no network.

    This is both the always-present skeleton (title, hours section, per-project one-liners,
    cross-reference index) and the graceful-degradation fallback document. Every hard number in
    it is spot-checkable against the slice.
    """
    return _stitch(slice_bundle, {}, None)


# ---------------------------------------------------------------- map / reduce prompt builders

# Machine markers of the Throughline build CLI's pipeline output (ticket 50). A review-bot
# verdict ("Reviewed: PASS" / "reviewed: rework ...") and the "[implemented_at:" implementation
# footer are the two unambiguous machine signatures we filter on. These same markers ALSO serve
# as the "verbatim machine-written build brief" signature: a ticket DESCRIPTION that carries one
# is a generated brief, not hand-written prose. The brief heuristic is deliberately MARKER-based
# and conservative - it does NOT key on structural markdown (`## Acceptance criteria`, `- [ ]`
# checklists), because this repo's real hand-written tickets use that too (e.g. ticket 49's own
# body), and dropping a real product doc is worse than keeping a stray brief. Can be tightened
# once the live corpus is inspected.
_BUILD_REVIEW_RE = re.compile(r"reviewed:\s*(pass|rework)", re.I)
_BUILD_IMPL_MARKER = "[implemented_at:"


def _is_build_noise(text) -> bool:
    """True when `text` is machine-generated build-pipeline output to exclude from the corpus.

    Catches a review-bot verdict (`reviewed: pass|rework`, case-insensitive, tolerant of
    surrounding text/whitespace) and the `[implemented_at:` implementation marker (case-
    insensitive). A ticket description that carries either is treated as a verbatim build brief
    and dropped - the marker IS the brief signature (see the module comment above). Conservative
    by design: structural markdown alone is never a signal. Empty/whitespace text is NOT noise
    (returns False) - the caller simply emits no body for it.
    """
    if not text or not text.strip():
        return False
    if _BUILD_IMPL_MARKER.lower() in text.lower():
        return True
    if _BUILD_REVIEW_RE.search(text):
        return True
    return False


# Caps on the compact evolution summary placed in the map corpus (ticket 53, 7.5). Bounded so a
# large window's changed-file / activity lists (and the on-demand diff heads) can never dominate
# the corpus budget; unbounded diff text is never dumped here.
_EVOLUTION_MAX_CHANGED = 15
_EVOLUTION_MAX_AREAS = 6
_EVOLUTION_MAX_ITEMS = 8
_EVOLUTION_MAX_DIFFS = 3


def _format_evolution(ev) -> str:
    """A compact, bounded 'changed in this period' summary from a build_slice evolution section
    (ticket 53, 7.5): the changed docs/manifests (path + version count), the churn-by-area top
    areas, counts of tickets completed / PRs merged / releases, and the bounded on-demand diff
    heads. Returns '' when there is nothing to say. This is what grounds a date-range report's
    'what's been done'. Never dumps unbounded diff text - the diff summaries are already char-
    bounded upstream and only the top few are surfaced."""
    if not isinstance(ev, dict):
        return ""
    lines: list = []
    changed = ev.get("changed_files") or []
    if changed:
        lines.append("Changed docs/manifests this period:")
        for cf in changed[:_EVOLUTION_MAX_CHANGED]:
            lines.append(f"- {cf.get('path')} ({cf.get('version_count')} versions)")
    dirs = ev.get("churn_by_area_dir") or []
    if dirs:
        top = ", ".join(f"{a.get('area')} ({a.get('churn')})" for a in dirs[:_EVOLUTION_MAX_AREAS])
        lines.append(f"Churn by area (dir): {top}")
    langs = ev.get("churn_by_area_lang") or []
    if langs:
        top = ", ".join(f"{a.get('area')} ({a.get('churn')})" for a in langs[:_EVOLUTION_MAX_AREAS])
        lines.append(f"Churn by area (lang): {top}")
    tc = ev.get("tickets_completed") or []
    pm = ev.get("prs_merged") or []
    tr = ev.get("tags_released") or []
    lines.append(
        f"Completed {len(tc)} ticket(s), merged {len(pm)} PR(s), released {len(tr)} tag(s) "
        "this period."
    )
    for t in tc[:_EVOLUTION_MAX_ITEMS]:
        lines.append(f"- ticket {t.get('identifier')}: {t.get('title')}")
    for p in pm[:_EVOLUTION_MAX_ITEMS]:
        lines.append(f"- PR #{p.get('number')}: {p.get('title')}")
    for tag in tr[:_EVOLUTION_MAX_ITEMS]:
        lines.append(f"- release {tag.get('release_name') or tag.get('name')}")
    for d in (ev.get("diffs") or [])[:_EVOLUTION_MAX_DIFFS]:
        summary = d.get("summary") or ""
        if d.get("kind") == "diff" and summary:
            lines.append(f"Diff of {d.get('path')} (bounded):\n{summary}")
        elif d.get("kind") == "new" and summary:
            lines.append(f"New in window {d.get('path')} (head):\n{summary}")
    if ev.get("local_only"):
        lines.append(
            "Note: this project has local-only repos - the evolution index/diffs are partial "
            "(those repos are snapshot-only)."
        )
    # Only content-bearing when there is at least one changed file or activity item.
    if not (changed or dirs or langs or tc or pm or tr):
        return ""
    return "[evolution: changed in this period]\n" + "\n".join(lines)


def _build_project_corpus(project, budget) -> tuple:
    """Return (corpus_text, dropped_or_None), corpus capped to `budget` chars.

    Priority (drop the TAIL, never silently): the already-ranked repo_files (docs -> manifests
    -> source), then commit subjects+bodies (most-recent-first), then the 6.4/6.5 qualitative
    corpus - ticket, then PR, then release text (ticket 50). Whatever does not fit is dropped and
    counted PER KIND so the caller can log it. A single first chunk larger than the whole budget
    is hard-truncated rather than dropped, so the model still gets some grounding.

    Ticket/PR/release text is the slice's ALREADY-selected text, consumed as-is: build_slice
    deliberately does NOT date-filter tickets/PRs (a ticket's timestamps are a different axis than
    commit activity - see report._project_tickets), so this adds no new windowing. Each body is
    run through the _is_build_noise gate so machine-written briefs and review-bot verdicts never
    reach the model, but a ticket's identifier/state/title one-liner ALWAYS survives (signal at
    deep-dive altitude even when the body is generated).
    """
    slug = project.get("project_slug")
    chunks = []  # (kind, text)
    for f in project.get("repo_files") or []:
        path = f.get("path") or ""
        lang = f.get("lang") or ""
        content = f.get("content") or ""
        chunks.append(("file", f"[file: {path} ({lang})]\n{content}"))
    for c in project.get("commits") or []:
        date = c.get("authored_date_local") or ""
        subject = c.get("subject") or ""
        body = c.get("body") or ""
        text = f"[commit {date}] {subject}"
        if body:
            text += "\n" + body
        chunks.append(("commit", text))
    for t in project.get("tickets") or []:
        ident = t.get("identifier") or t.get("id") or ""
        state = t.get("state") or ""
        title = t.get("title") or ""
        # The one-liner ALWAYS survives; the description only if it is not a machine brief.
        text = f"[ticket {ident} ({state})] {title}"
        desc = t.get("description") or ""
        if desc and not _is_build_noise(desc):
            text += "\n" + desc
        for cm in t.get("comments") or []:
            body = cm.get("body") or ""
            if body and not _is_build_noise(body):  # drops reviewed:pass/rework + [implemented_at:]
                actor = cm.get("actor") or ""
                text += f"\n[comment {actor}] {body}"
        chunks.append(("ticket", text))
    for p in project.get("prs") or []:
        number = p.get("number")
        state = p.get("state") or ""
        title = p.get("title") or ""
        text = f"[PR #{number} ({state})] {title}"
        body = p.get("body") or ""
        if body and not _is_build_noise(body):
            text += "\n" + body
        chunks.append(("pr", text))
    for tag in project.get("tags") or []:
        # Only true releases with a real body; non-release tags carry no narrative.
        if not tag.get("is_release"):
            continue
        release_body = tag.get("release_body") or ""
        if not release_body:
            continue
        name = tag.get("release_name") or tag.get("name") or ""
        text = f"[release {name}]"
        if not _is_build_noise(release_body):  # release notes are usually human, gate anyway
            text += "\n" + release_body
        chunks.append(("release", text))
    # ticket 53 (7.5): a compact windowed "what changed in this period" summary AFTER the release
    # chunks - changed docs/manifests, churn-by-area, ticket/PR/release counts, and the bounded
    # on-demand diff heads. This is what grounds a date-range "what's been done" report.
    evolution_text = _format_evolution(project.get("evolution"))
    if evolution_text:
        chunks.append(("evolution", evolution_text))

    kept: list = []
    used = 0
    dropped_by_kind: dict = {}
    stop = False
    for kind, text in chunks:
        add = len(text) + (2 if kept else 0)  # 2 = the "\n\n" join
        if not stop and used + add <= budget:
            kept.append(text)
            used += add
        else:
            stop = True
            dropped_by_kind[kind] = dropped_by_kind.get(kind, 0) + 1

    if not kept and chunks:
        # First chunk alone exceeds the budget: keep a hard-truncated head so there is grounding.
        kind0, text0 = chunks[0]
        kept = [text0[:budget]]
        dropped_by_kind[kind0] = dropped_by_kind.get(kind0, 0) - 1

    corpus = "\n\n".join(kept)
    if len(corpus) > budget:
        corpus = corpus[:budget]

    dropped_files = dropped_by_kind.get("file", 0)
    dropped_commits = dropped_by_kind.get("commit", 0)
    dropped_tickets = dropped_by_kind.get("ticket", 0)
    dropped_prs = dropped_by_kind.get("pr", 0)
    dropped_releases = dropped_by_kind.get("release", 0)
    dropped_evolution = dropped_by_kind.get("evolution", 0)  # ticket 53 (7.5)

    dropped = None
    if any((dropped_files, dropped_commits, dropped_tickets, dropped_prs, dropped_releases,
            dropped_evolution)):
        # note mentions every non-zero dropped kind, in corpus order (files -> ... -> evolution).
        parts = []
        for count, label in (
            (dropped_files, "file(s)"),
            (dropped_commits, "commit(s)"),
            (dropped_tickets, "ticket(s)"),
            (dropped_prs, "PR(s)"),
            (dropped_releases, "release(s)"),
            (dropped_evolution, "evolution section(s)"),
        ):
            if count:
                parts.append(f"{count} {label}")
        dropped = {
            "project_slug": slug,
            "dropped_commits": dropped_commits,
            "dropped_files": dropped_files,
            "dropped_tickets": dropped_tickets,
            "dropped_prs": dropped_prs,
            "dropped_releases": dropped_releases,
            "dropped_evolution": dropped_evolution,
            "note": (
                f"corpus for {slug} exceeded the {budget}-char project budget; dropped "
                + ", ".join(parts)
                + " from the tail"
            ),
        }
    return corpus, dropped


# Defensive cap on the baseline profile text placed in the MAP header (ticket 52, 7.4). The
# header is sized OUT of the corpus budget, so the profile survives corpus truncation - but a
# pathological profile must not consume the whole request either, hence this ceiling.
_MAX_PROFILE_HEADER_CHARS = 4000


def _profile_coverage_note(coverage) -> str:
    """A compact 'what is missing' note from a project_profiles coverage dict, so the model knows
    what the profile could NOT be built from and does not fabricate it. Kept local (not imported
    from worklog.profile) so report_agent stays free of that module's import. Empty string for a
    None/non-dict coverage."""
    if not isinstance(coverage, dict):
        return ""
    missing = []
    if not coverage.get("readme_found"):
        missing.append("README not found")
    if not coverage.get("commit_bodies"):
        missing.append("no commit message bodies")
    if not coverage.get("manifests_found"):
        missing.append("no dependency manifests")
    if coverage.get("file_source") == "none":
        missing.append("no file snapshots")
    return "; ".join(missing) if missing else "full (README, docs, manifests, commit bodies)"


def _build_map_content(project, budget) -> tuple:
    """Build the MAP user content for one project, guaranteed <= `budget` chars.

    A compact metadata header (name, cross-ref id, domain, status, languages), then - when the
    project carries a stored baseline profile (ticket 52, 7.4) - the profile_md + a compact
    coverage note, then the budget-bounded corpus. All the instructions live in _MAP_SYSTEM, so
    the user content is almost entirely corpus - the header (profile included) is sized out of the
    budget so header+corpus <= budget, meaning the profile survives corpus truncation.
    """
    slug = project.get("project_slug")
    name = project.get("display_name") or slug
    domain = project.get("domain") or "unspecified"
    status = project.get("status") or "unspecified"
    langs = ", ".join(project.get("languages") or []) or "unspecified"

    profile_block = ""
    profile = project.get("profile")
    if isinstance(profile, dict) and profile.get("profile_md"):
        profile_md = str(profile["profile_md"])[:_MAX_PROFILE_HEADER_CHARS]
        note = _profile_coverage_note(profile.get("coverage"))
        profile_block = (
            "Baseline profile (background on what this project IS - use it to ground the write-up, "
            "do NOT restate it verbatim):\n"
            + profile_md
            + "\n"
            + (f"Profile coverage: {note}\n" if note else "")
            + "\n"
        )

    header = (
        f"Project: {name} (cross-ref id: {slug})\n"
        f"Domain: {domain}; Status: {status}; Languages: {langs}\n\n"
        + profile_block
        + "Corpus (project docs, manifests, recent commit messages, and ticket / PR / release "
        "text - ground your write-up ONLY in the text below):\n\n"
    )
    corpus, dropped = _build_project_corpus(project, max(0, budget - len(header)))
    content = header + corpus
    return content[:budget], dropped


def _build_reduce_content(slice_bundle, project_prose) -> str:
    """Build the REDUCE user content: the deterministic figures + the drafted per-project prose.

    The model is told to use ONLY these numbers, and to synthesize the per-project drafts into an
    executive summary + month-by-month narrative + theme rollups. Capped at _MAX_REDUCE_CHARS.
    """
    name_map = _slug_display_map(slice_bundle)
    figures = [
        _render_title(slice_bundle),
        _render_hours_section(slice_bundle),
        _render_cross_reference(slice_bundle),
        _render_month_stub(slice_bundle),  # timeline highlights (per-month hours + commit tally)
    ]
    numbers_block = "\n\n".join(f for f in figures if f)

    drafts = []
    for p in slice_bundle.get("projects") or []:
        slug = p.get("project_slug")
        name = name_map.get(slug, slug)
        prose = project_prose.get(slug)
        body = prose.strip() if prose else _project_oneliner(p)
        drafts.append(f"### {name}\n{body}")
    drafts_block = "\n\n".join(drafts)

    content = (
        "DETERMINISTIC FIGURES (use ONLY these exact numbers for any figure you cite; never "
        "invent counts, hours, or dates):\n\n"
        + numbers_block
        + "\n\nPER-PROJECT WRITE-UPS (already drafted and rendered elsewhere in the report; "
        "synthesize their arcs and themes rather than restating each one, and refer to the "
        "projects by these exact display names):\n\n"
        + drafts_block
    )
    return content[:_MAX_REDUCE_CHARS]


# ----------------------------------------------------------------- selection-scaled budget


def _config_int(conn, key, default: int) -> int:
    """A config-table value read as an int, falling back to `default` for missing/blank/non-int.

    Guards _scaled_project_budget against a corrupt config row OR an unavailable config table
    (a db that predates migration 0001, same never-raises discipline as the report_cache path):
    any DB error, a None, or a value int() can't parse degrades to the code default for that key.
    """
    try:
        raw = store.get_config(conn, key, None)
        if raw is None:
            return default
        return int(str(raw).strip())
    except (ValueError, TypeError, sqlite3.Error):
        return default


def _scaled_project_budget(conn, n: int) -> int:
    """Per-project MAP char budget for a selection of `n` projects (ticket 49 cost model).

    total // n clamped to [floor, cap]; all three bounds come from the config table with the
    module's _CHAR_BUDGET_*_DEFAULT code defaults (see the constants block for the cost model).
    n<=0 is treated as 1. Never raises - _config_int absorbs bad config values.
    """
    total = _config_int(conn, "report.char_budget_total", _CHAR_BUDGET_TOTAL_DEFAULT)
    floor = _config_int(conn, "report.char_budget_min", _CHAR_BUDGET_MIN_DEFAULT)
    cap = _config_int(conn, "report.char_budget_max", _CHAR_BUDGET_MAX_DEFAULT)
    return max(floor, min(cap, total // max(1, n)))


# --------------------------------------------------------------------------- public API


def generate_report(
    slice_bundle,
    *,
    narrate: bool = True,
    apirouter_url: str | None = None,
    apirouter_key: str | None = None,
    tier: str | None = None,
    env_path=None,
    fetch=None,
    timeout: float = DEFAULT_TIMEOUT,
    max_tokens: int = DEFAULT_REPORT_MAX_TOKENS,
    project_char_budget: int | None = None,
    progress=None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """Turn a report slice (worklog.report.build_slice) into a marketing-skewed markdown report.

    PURE over the slice (iterates slice_bundle["projects"] directly, no DB access) UNLESS `conn`
    is passed - see below. Returns {"markdown": str, "narrated": bool, "dropped": [
    {project_slug, dropped_commits, dropped_files, note} ... ]}.

    `project_char_budget` (ticket 49): the per-project MAP corpus cap. Default None means
    "resolve it here": an explicit int overrides everything (used by the tests); else, if a conn
    is available, _scaled_project_budget splits a config-driven pool across the selection so a
    single-project deep dive gets a materially larger budget (see the _CHAR_BUDGET_* constants);
    else it falls back to DEFAULT_PROJECT_CHAR_BUDGET.

    `conn` (optional, ticket 45): a sqlite3 connection whose db carries the report_cache table
    (migration 0006). With conn, every map/reduce dispatch is fronted by the cache: key =
    sha256(system + "\\x00" + user content), hit -> the cached prose is replayed verbatim with
    NO api-router call, miss -> dispatch and (only on a non-None response) store. Because the
    key hashes the entire model input, any corpus/window/selection/budget/prompt change is
    automatically a miss - that IS the invalidation. Deterministic sections are recomputed
    fresh every run regardless. conn=None (the default) is byte-identical to the uncached
    path, and any cache read/write failure degrades to uncached (never raises). The conn must
    honor SQLite thread affinity: use it from the thread that runs generate_report (see
    worklog/web.py's _run_report_job, which passes the worker thread's own connection).

    When narrate is True and an api-router is configured/reachable, runs MAP (one generation-tier
    dispatch per project, over its budget-bounded corpus) + REDUCE (one dispatch that stitches
    the deterministic figures and per-project prose into the summary/timeline/themes). Every hard
    number comes from render_deterministic, never the model. NEVER raises: any dispatch that
    fails or is unconfigured degrades to the deterministic document; `narrated` is True iff at
    least one AI section was produced.

    `progress` (optional): a callable taking one string, invoked before each per-project MAP
    dispatch ("project i/N: <slug>") and before the REDUCE ("assembling report") so a slow
    map-reduce run (many api-router calls) can surface status to a caller (see worklog/web.py's
    job+poll endpoint). Default None is a no-op; it never changes the return value or the
    dispatch behavior, and only fires when narration actually dispatches (narrate + a configured
    router), so the deterministic/degraded paths stay exactly as they were.
    """
    report_progress = progress or (lambda _m: None)
    dropped: list = []
    projects = slice_bundle.get("projects") or []

    # Resolve the effective per-project char budget ONCE (ticket 49). An explicit
    # project_char_budget wins verbatim (preserves the tests' fixed-budget path); otherwise, when
    # a conn is available, scale a config-driven pool by the selection size so a single-project
    # deep dive gets a materially larger corpus; with neither, fall back to the flat default.
    if project_char_budget is not None:
        effective_budget = project_char_budget
    elif conn is not None:
        effective_budget = _scaled_project_budget(conn, len(projects))
    else:
        effective_budget = DEFAULT_PROJECT_CHAR_BUDGET

    url = key = resolved_tier = None
    if narrate:
        url, key, resolved_tier = _resolve_router(apirouter_url, apirouter_key, tier, env_path)
    dispatch_enabled = bool(narrate and url)

    project_prose: dict = {}
    reduce_prose = None
    narrated = False
    cache_hits = cache_misses = 0

    def cached_dispatch(system, content, kind):
        """_dispatch with the report_cache in front when a conn was provided (ticket 45).

        Hit -> the cached response verbatim, no api-router call. Miss -> _dispatch, and only a
        NON-None response is stored (a failed dispatch never poisons the cache). With conn=None
        this is exactly _dispatch - no cache reads or writes at all.
        """
        nonlocal cache_hits, cache_misses
        ckey = None
        if conn is not None:
            try:
                ckey = _cache_key(system, content)
            except ValueError:  # un-encodable input (lone surrogate) - degrade to uncached,
                ckey = None     # matching _dispatch's own catch for the same input
            if ckey is not None:
                cached = _cache_get(conn, ckey)
                if cached is not None:
                    cache_hits += 1
                    return cached
                cache_misses += 1
        text = _dispatch(
            system, content,
            url=url, key=key, tier=resolved_tier,
            fetch=fetch, timeout=timeout, max_tokens=max_tokens,
        )
        if ckey is not None and text is not None:
            _cache_put(conn, ckey, kind, text)
        return text

    if dispatch_enabled:
        # MAP: one dispatch per project over its budget-bounded corpus; log every drop.
        total = len(projects)
        for i, project in enumerate(projects, 1):
            slug = project.get("project_slug")
            report_progress(f"project {i}/{total}: {slug}")
            content, drop = _build_map_content(project, effective_budget)
            if drop:
                dropped.append(drop)
                _log.warning("report_agent: %s", drop["note"])
            prose = cached_dispatch(_MAP_SYSTEM, content, "map")
            project_prose[slug] = prose
            if prose:
                narrated = True

        # REDUCE: a single assembly dispatch over the deterministic figures + per-project prose.
        report_progress("assembling report")
        reduce_prose = cached_dispatch(
            _REDUCE_SYSTEM, _build_reduce_content(slice_bundle, project_prose), "reduce"
        )
        if reduce_prose:
            narrated = True

        if conn is not None:
            # One summary line per run, same channel as the drop-logging above.
            _log.info("report_agent: cache %d hits / %d misses", cache_hits, cache_misses)

    markdown = _stitch(slice_bundle, project_prose, reduce_prose)
    return {"markdown": markdown, "narrated": narrated, "dropped": dropped}
