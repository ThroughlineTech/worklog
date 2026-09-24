"""worklog CLI (ticket 18, Phase 3.2): argparse front end over worklog.query's shared core.

Invocation: `python -m worklog.cli <verb> ...` (see worklog/__main__.py for the `python -m
worklog` alias, which just delegates to this module's main()). No console-script entry point
is registered - the repo has no pyproject.toml / setup.py / setup.cfg (checked: none exist
at the repo root), so `python -m worklog.cli` is the simplest invocation requiring no
packaging changes, and matches every other module in this package, which is already run as
`python -m worklog.<module>` (oracle.py, init_db.py, the four harvesters) rather than via a
console-script wrapper.

DB path convention: every existing entrypoint in this package (harvest_git_mirror.py,
harvest_git_ssh.py, harvest_github.py, harvest_plane.py, oracle.py, init_db.py) takes a
`db_path` CLI argument defaulting to "worklog.db" in the current directory - there is no
WORKLOG_DB (or similarly named) environment variable anywhere in this repo (checked via grep
across the whole tree). This CLI follows the SAME DEFAULT ("worklog.db") but exposes it as a
top-level `--db PATH` OPTION rather than a bare positional: several subcommands here already
consume a positional argument of their own (`project SLUG`, `search TEXT`), so a second bare
positional for the db path would be ambiguous/awkward to place with argparse subparsers.
`--db` must be given before the subcommand name, e.g. `worklog --db mydb.db recent --days 14`.

Table vs JSON: every query subcommand (recent/project/simultaneous/hours/timeline/search)
takes a `--json` flag; with it, the command prints `json.dumps(result, indent=2)` of exactly
what worklog.query returned (no reshaping). Without it, a plain ASCII table is printed (fixed-
width columns, two-space separated, no box-drawing characters - this repo's ASCII-only rule,
docs/WORKFLOW.md line 9 / AGENTS.md, applies to everything this CLI emits). `harvest` has no
--json (it is an action, not a query) and always prints a short plain-text summary of what ran.

This module builds strictly on top of worklog.query's public functions (recent/project/
simultaneous/hours/timeline/search) - no SQL or query logic is duplicated here.
"""

from __future__ import annotations

import argparse
import difflib
import json
import pathlib
import sys
from datetime import date, datetime, timezone

from . import config as configmod
from . import db as dbmod
from . import deep_dive
from . import harvest_git_mirror
from . import harvest_git_ssh
from . import harvest_github
from . import harvest_plane
from . import harvest_run
from . import profile
from . import query
from . import store

DEFAULT_DB = "worklog.db"

# ------------------------------------------------------------------- harvest source mapping
#
# docs/WORKFLOW.md Section 7's CLI line lists exactly THREE source buckets:
#   `worklog harvest [--full] [--sources git,plane,github] [--machines ...]`
# but Section 3 documents FOUR harvester modules: git_mirror (3.1), git_ssh (3.2), github
# (3.3), plane (3.4). "git" is therefore the umbrella token for BOTH git harvesters (mirror +
# ssh) - the CLI's 3-bucket vocabulary maps onto the 4 underlying harvest_highwater `source`
# values, with "git" expanding to two. This is the ticket's documented judgment call: the
# aliases below also accept "git_mirror" / "git_ssh" explicitly for callers who want just one
# of the two git harvesters, but "git" (both) is what Section 7's example line means.
_SOURCE_MODULES = {
    "git_mirror": harvest_git_mirror,
    "git_ssh": harvest_git_ssh,
    "github": harvest_github,
    "plane": harvest_plane,
}
_SOURCE_ALIASES = {
    "git": ["git_mirror", "git_ssh"],
    "git_mirror": ["git_mirror"],
    "git_ssh": ["git_ssh"],
    "github": ["github"],
    "plane": ["plane"],
}
ALL_SOURCES = ["git_mirror", "git_ssh", "github", "plane"]


def _resolve_sources(sources_arg: str | None) -> list[str]:
    """Expand a `--sources` comma-list (e.g. 'git,plane') into harvester module names.

    None/empty means "everything" (ALL_SOURCES). Order-preserving, de-duplicated. Raises
    ValueError on an unrecognized token so the CLI can report a clean usage error.
    """
    if not sources_arg or not sources_arg.strip():
        return list(ALL_SOURCES)
    out: list[str] = []
    for tok in sources_arg.split(","):
        tok = tok.strip().lower()
        if not tok:
            continue
        if tok not in _SOURCE_ALIASES:
            raise ValueError(
                f"unknown harvest source: {tok!r} "
                "(expected one of: git, git_mirror, git_ssh, github, plane)"
            )
        for name in _SOURCE_ALIASES[tok]:
            if name not in out:
                out.append(name)
    return out


def _build_harvest_argv(source: str, db_path: str, full: bool, machines: list[str]) -> list[str]:
    """The argv to hand to `_SOURCE_MODULES[source].main(argv)` for one source.

    NOTE: harvest_git_ssh.main() has NO --full flag (its harvest() has no full-rescan concept -
    see worklog/harvest_git_ssh.py; unlike the other three harvesters it always just re-scans
    since/until with no expensive per-item skip to bypass), so --full is deliberately NOT
    forwarded to it even when `--full` was passed at the worklog CLI level - forwarding it
    would make git_ssh's own argparse fail with "unrecognized arguments". --machines is only
    meaningful for git_ssh (the SSH-scan harvester); the other three sources ignore it (there is
    nothing machine-scoped about a GitHub/Plane/mirror fetch).
    """
    argv = [db_path]
    if source == "git_ssh":
        for m in machines:
            argv += ["--machine", m]
        return argv
    if full:
        argv.append("--full")
    return argv


# --------------------------------------------------------------------------- ASCII table

def _cell(value) -> str:
    """Render one value for table display. ASCII only; floats use %g (trims trailing zeros)
    so golden-output tests get a stable, deterministic rendering byte-for-byte."""
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _table(rows: list[dict], columns: list[str]) -> str:
    """Render `rows` (each a dict) as a plain fixed-width ASCII table over `columns`.

    Header (uppercased column names) + a dashed rule + one line per row, columns separated by
    two spaces. No box-drawing characters. Column width = max(len(header), len(every cell) in
    that column). Always shows the header/rule even when `rows` is empty, so a caller wanting
    an explicit "no rows" message prints that separately rather than getting a bare table.
    """
    str_rows = [{c: _cell(r.get(c)) for c in columns} for r in rows]
    widths = {c: len(c) for c in columns}
    for sr in str_rows:
        for c in columns:
            widths[c] = max(widths[c], len(sr[c]))
    lines = ["  ".join(c.upper().ljust(widths[c]) for c in columns).rstrip()]
    lines.append("  ".join("-" * widths[c] for c in columns).rstrip())
    for sr in str_rows:
        lines.append("  ".join(sr[c].ljust(widths[c]) for c in columns).rstrip())
    return "\n".join(lines)


# ------------------------------------------------------------------------ query commands

# query.recent()'s window is anchored to the harvested data's own MAX(authored_date_local),
# not wall-clock "now" (see worklog/query.py's recent() docstring) - a stalled harvest would
# otherwise silently make week-old activity look "recent" with no signal to the user. This
# stays a CLI-only warning on stderr (never stdout) so it cannot perturb the golden table/
# JSON output, and does not change query.recent()'s locked return shape.
_STALE_DAYS = 3


def _warn_if_stale(conn, today: date | None = None) -> None:
    max_date = conn.execute("SELECT MAX(authored_date_local) FROM commits").fetchone()[0]
    if not max_date:
        return
    today = today or date.today()
    age = (today - date.fromisoformat(max_date)).days
    if age > _STALE_DAYS:
        print(
            f"warning: most recent harvested commit is {age} days old ({max_date}) - "
            "`recent` windows relative to that date, not today; check the harvest is running",
            file=sys.stderr,
        )


def _emit_narration(args: argparse.Namespace, result) -> None:
    """If --narrate is set, print a prose summary of `result` (Phase 5 / ticket 25, 5.2).

    Off by default (data-first). In table mode the narration follows the data on stdout; in
    --json mode it goes to STDERR so stdout stays valid JSON (and the golden-output tests, which
    never pass --narrate, are untouched). When the api-router is unconfigured/unreachable,
    query.narrate() returns None and we note that on stderr rather than erroring - the exact
    graceful-degradation the ticket asks for.
    """
    if not getattr(args, "narrate", False):
        return
    text = query.narrate(result)
    if text is None:
        print(
            "narration unavailable (api-router not configured or unreachable); showing data only",
            file=sys.stderr,
        )
        return
    if args.json:
        print(text, file=sys.stderr)
    else:
        print()
        print("narration:")
        print(text)


def cmd_recent(args: argparse.Namespace) -> int:
    conn = dbmod.connect(args.db)
    try:
        _warn_if_stale(conn)
        rows = query.recent(conn, days=args.days, author=args.author)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        _emit_narration(args, rows)
        return 0
    if not rows:
        print("(no active projects in window)")
        return 0
    flat = [
        {
            "project_slug": r["project_slug"],
            "active_days": r["active_days"],
            "commits": r["commits"],
            "churn": r["churn"],
            "open_tickets": r["open_tickets"],
            "top_subjects": "; ".join(r["top_subjects"]),
        }
        for r in rows
    ]
    print(_table(flat, ["project_slug", "active_days", "commits", "churn", "open_tickets", "top_subjects"]))
    _emit_narration(args, rows)
    return 0


def cmd_project(args: argparse.Namespace) -> int:
    conn = dbmod.connect(args.db)
    try:
        result = query.project(conn, args.slug, by=args.by, since=args.since, until=args.until)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        _emit_narration(args, result)
        return 0
    lines = [f"project: {result['project_slug']} (by={result['by']})", ""]
    if result["buckets"]:
        lines.append(_table(result["buckets"], ["bucket", "commits", "churn", "active_days", "hours"]))
    else:
        lines.append("(no activity in range)")
    lines.append("")
    lines.append("tickets:")
    if result["tickets"]:
        flat = [
            {
                "id": t["id"],
                "identifier": t["identifier"],
                "title": t["title"],
                "state": t["state"],
                "completed_utc": t["completed_utc"],
            }
            for t in result["tickets"]
        ]
        lines.append(_table(flat, ["id", "identifier", "title", "state", "completed_utc"]))
    else:
        lines.append("(no tickets)")
    lines.append("")
    lines.append("machines: " + (", ".join(result["machines"]) if result["machines"] else "(none)"))
    print("\n".join(lines))
    _emit_narration(args, result)
    return 0


def cmd_simultaneous(args: argparse.Namespace) -> int:
    conn = dbmod.connect(args.db)
    try:
        result = query.simultaneous(conn, by=args.by, since=args.since, until=args.until)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        _emit_narration(args, result)
        return 0
    lines = [f"simultaneous (by={result['by']})", ""]
    if result["buckets"]:
        for b in result["buckets"]:
            lines.append(f"bucket {b['bucket']} (total_commits={b['total_commits']})")
            flat = [
                {
                    "project_slug": p["project_slug"],
                    "commits": p["commits"],
                    "churn": p["churn"],
                    "active_days": p["active_days"],
                    "share": round(p["share"], 3),
                }
                for p in b["projects"]
            ]
            lines.append(_table(flat, ["project_slug", "commits", "churn", "active_days", "share"]))
            lines.append("")
    else:
        lines.append("(no buckets in range)")
        lines.append("")
    lines.append("cooccurrence:")
    if result["cooccurrence"]:
        lines.append(_table(result["cooccurrence"], ["project_a", "project_b", "shared_active_days"]))
    else:
        lines.append("(no overlapping projects)")
    print("\n".join(lines))
    _emit_narration(args, result)
    return 0


def cmd_hours(args: argparse.Namespace) -> int:
    conn = dbmod.connect(args.db)
    try:
        rows = query.hours(conn, by=args.by, project=args.project)
    finally:
        conn.close()
    if args.by == "month":
        # v_hours LEFT JOINs the config-seeded factor table (worklog/migrations/0001), so a
        # month with commits but no configured hours_factor.YYYY-MM silently carries
        # factor=hours=None rather than erroring (Phase 3 audit follow-up). Surface it on
        # stderr instead of leaving it silent; stdout (table/JSON) is unchanged.
        missing = sorted({r["month"] for r in rows if r.get("factor") is None})
        if missing:
            print(
                "warning: no hours_factor configured for month(s): " + ", ".join(missing) +
                " - hours will show blank for them; add to worklog.toml [hours.factors] "
                "and re-seed",
                file=sys.stderr,
            )
    if args.json:
        print(json.dumps(rows, indent=2))
        _emit_narration(args, rows)
        return 0
    if not rows:
        print("(no hours data)")
        return 0
    if args.by == "month":
        cols = [
            "month", "project_slug", "commits", "active_days", "month_active_days",
            "factor", "month_hours", "blend", "hours",
        ]
    else:
        cols = ["project_slug", "commits", "active_days", "hours"]
    print(_table(rows, cols))
    _emit_narration(args, rows)
    return 0


def cmd_timeline(args: argparse.Namespace) -> int:
    conn = dbmod.connect(args.db)
    try:
        rows = query.timeline(conn, since=args.since, until=args.until)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        _emit_narration(args, rows)
        return 0
    if not rows:
        print("(no timeline rows in range)")
        return 0
    print(_table(rows, ["project_slug", "bucket", "commits", "churn"]))
    _emit_narration(args, rows)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    conn = dbmod.connect(args.db)
    try:
        result = query.search(conn, args.text)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
        _emit_narration(args, result)
        return 0
    lines = ["commits:"]
    if result["commits"]:
        lines.append(_table(result["commits"], ["sha", "project_slug", "authored_date_local", "subject"]))
    else:
        lines.append("(no matching commits)")
    lines.append("")
    lines.append("tickets:")
    if result["tickets"]:
        flat = [
            {"id": t["id"], "identifier": t["identifier"], "title": t["title"], "state": t["state"]}
            for t in result["tickets"]
        ]
        lines.append(_table(flat, ["id", "identifier", "title", "state"]))
    else:
        lines.append("(no matching tickets)")
    print("\n".join(lines))
    _emit_narration(args, result)
    return 0


# ----------------------------------------------------------------------- harvest command

def cmd_harvest(args: argparse.Namespace) -> int:
    try:
        sources = _resolve_sources(args.sources)
    except ValueError as e:
        print(f"error: {e}")
        return 2
    machines = [m.strip() for m in args.machines.split(",") if m.strip()] if args.machines else []

    # Record one harvest_runs row per invocation (ticket 24, 5.1): count commits before/after
    # so commits_added reflects the union-by-SHA delta regardless of which sources ran. See
    # worklog/harvest_run.py. The scheduled systemd harvest runs exactly this CLI path, which
    # is what satisfies ticket 24's "harvest runs are recorded in harvest_runs" line.
    before = harvest_run.count_commits(args.db)
    started = harvest_run.utc_now()

    results: list[tuple[str, int]] = []
    for name in sources:
        argv = _build_harvest_argv(name, args.db, args.full, machines)
        module = _SOURCE_MODULES[name]
        rc = module.main(argv)
        results.append((name, rc))

    # Phase 7 (ticket 52, 7.4): regenerate the baseline project_profiles for any project whose
    # corpus_fingerprint changed this harvest. Fingerprint-gated + never-raises, so an unchanged
    # project costs nothing (zero api-router calls) and a profile failure (router down, malformed
    # manifest) can NEVER fail the harvest or the harvest_runs recording below. Opens its own conn
    # (each harvester module.main above opened + closed its own).
    try:
        pconn = dbmod.connect(args.db)
        try:
            profile.refresh_all(pconn)
        finally:
            pconn.close()
    except Exception as e:  # noqa: BLE001 - a profile failure must not fail the harvest
        print(f"  profiles: skipped ({e})")

    harvest_run.record(
        args.db,
        sources=sources,
        started_utc=started,
        finished_utc=harvest_run.utc_now(),
        commits_added=harvest_run.count_commits(args.db) - before,
        results=results,
        full=args.full,
        machines=machines,
    )

    summary = "harvest: sources=" + ",".join(sources)
    if machines:
        summary += " machines=" + ",".join(machines)
    if args.full:
        summary += " full"
    print(summary)
    for name, rc in results:
        print(f"  {name}: {'ok' if rc == 0 else f'FAILED (exit {rc})'}")
    return 0 if all(rc == 0 for _, rc in results) else 1


# ----------------------------------------------------------------------- deep-dive command
#
# The deep-dive engine (worklog/deep_dive.py, briefs 01-06) wired to the shell (brief 07). ONE
# verb covers recon/draft/revise and the origin-seed read/write; stdout carries ONLY the artifact
# (the dive markdown or a --json blob) so `worklog deep-dive <slug> > dive.md` yields a clean file,
# while lint violations, progress, warnings, and the router-down degradation note ALL go to stderr
# (mirrors _emit_narration). A router that will not resolve degrades to no prose and a NON-ZERO
# exit, never a traceback.

# The knob flags whose CLI defaults equal DeepDiveParams()'s defaults (see worklog/deep_dive.py):
# on the revise path only the ones the user actually changed become params_overrides, so an
# untouched knob keeps the PARENT dive's value instead of being clobbered by a CLI default.
_DIVE_KNOBS = ("length", "register", "stack", "audience", "emphasis", "format")


def _knob_overrides(args: argparse.Namespace) -> dict:
    """The knob flags the user actually changed from their defaults, as a params_overrides dict.

    Comparing against a fresh DeepDiveParams() (whose defaults are identical to these flags' argparse
    defaults) means an unpassed knob is omitted, so revise() inherits the parent dive's value for it
    rather than overwriting it with a CLI default.
    """
    defaults = deep_dive.make_params()
    return {
        knob: getattr(args, knob)
        for knob in _DIVE_KNOBS
        if getattr(args, knob) != getattr(defaults, knob)
    }


def _seed_card(seed: dict) -> str:
    """One origin seed as a plain ASCII key/value card (stdout, non-json read path)."""
    return "\n".join(
        [
            f"seed: {seed.get('project_slug')}",
            f"  visibility:   {seed.get('visibility')}",
            f"  origin_note:  {seed.get('origin_note')}",
            f"  must_include: {seed.get('must_include')}",
            f"  must_avoid:   {seed.get('must_avoid')}",
            f"  updated_utc:  {seed.get('updated_utc')}",
        ]
    )


def _recon_card(result: dict) -> str:
    """A recon result as a plain ASCII card for stdout (non-json). No box-drawing characters.

    A REUSED (stored) recon carries `stored`/`created_utc`/`stale` (deep_dive.load_recon); the header
    then says so and flags staleness, so a re-used recon is never mistaken for a freshly-run one."""
    tag = ""
    if result.get("stored"):
        created = result.get("created_utc") or "?"
        tag = f", stored {created}" + (", STALE - consider a refresh" if result.get("stale") else "")
    lines = [
        f"recon: {result.get('display_name')} ({result.get('slug')})  "
        f"[dive #{result.get('dive_id')}, prompt {result.get('prompt_version')}{tag}]",
        "",
        "positioning:",
        f"  {result.get('positioning', '')}",
        "",
    ]
    counts = result.get("counts") or {}
    lines.append("counts: " + (", ".join(f"{k}={v}" for k, v in counts.items()) or "(none)"))
    lines.append(f"profile_present: {result.get('profile_present')}")
    lines.append(f"visibility_guess: {result.get('visibility_guess')}")
    stack = result.get("stack") or []
    lines.append("stack: " + (", ".join(stack) if stack else "(none)"))
    lines.append("")
    lines.append("outline:")
    for sec in result.get("outline") or []:
        note = sec.get("note", "")
        lines.append(f"  - {sec.get('title', '')}: {note}" if note else f"  - {sec.get('title', '')}")
    lines.append("")
    lines.append("notable_activity:")
    lines.append(f"  {result.get('notable_activity', '')}")
    lines.append("")
    origins = result.get("origin_candidates") or []
    lines.append("origin_candidates:")
    lines.extend([f"  - {o}" for o in origins] or ["  (none)"])
    lines.append("")
    gaps = result.get("gaps") or []
    lines.append("gaps:")
    lines.extend([f"  - {g}" for g in gaps] or ["  (none)"])
    return "\n".join(lines)


def _emit_dive(args: argparse.Namespace, result: dict) -> int:
    """The shared draft/revise ARTIFACT-OUTPUT block: lint to stderr, artifact to stdout.

    Every lint violation goes to STDERR (one per line); then stdout carries ONLY the artifact - the
    full --json result, else the dive markdown ALONE. When there is no prose (the router would not
    resolve), a degradation note goes to stderr and the command exits NON-ZERO (1) with no traceback.
    """
    for v in result.get("lint") or []:
        print(
            f"lint {v.get('severity', '')} {v.get('rule', '')}: {v.get('text', '')}",
            file=sys.stderr,
        )
    if not result.get("markdown"):
        # No prose. Under --json still emit the result dict (it self-reports "markdown": null), but
        # ALWAYS note the degradation on stderr and exit NON-ZERO so a script - json or not - can
        # detect it via $?. The note distinguishes an unconfigured router from a configured one that
        # produced nothing (a timeout, the ticket-73 failure mode) - see deep_dive.no_prose_message.
        if args.json:
            print(json.dumps(result, indent=2))
        print(deep_dive.no_prose_message(result), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(result["markdown"])
    return 0


def _find_repo_root(path):
    """The nearest ancestor directory of `path` that contains a `.git` entry (file OR dir), or None.

    Walks from the target file's parent upward; the first ancestor holding a `.git` entry is the
    repo root. Used to place the dated archive under THAT repo's docs/, so a superseded dive is
    recoverable from the site repo itself, not only from the worklog database.
    """
    start = pathlib.Path(path).resolve().parent
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
    return None


def _export_dive(conn, args: argparse.Namespace, result: dict) -> int:
    """--out mode: render the dive's MDX to a file, printing (and, with --force, applying) a unified
    diff against any existing published target.

    STDOUT carries ONLY the unified diff (or nothing on a brand-new-file export) - the export
    "artifact" is the diff plus the written file. Lint, confirmations, and the router-down note ALL
    go to STDERR, matching the verb's artifact-on-stdout / noise-on-stderr contract. This is a
    DEV-MACHINE action by design: it writes into the site repo's working tree on the machine that has
    it checked out (the hub holds only bare mirrors and never writes a dev machine's tree).

    Refuses to overwrite an existing target without --force (prints the diff, exits non-zero, writes
    nothing). With --force it archives the SUPERSEDED (old) content to a dated docs/deep-dive-<date>.md
    copy BEFORE overwriting, so a regeneration never destroys the version it replaced.
    """
    # Lint to STDERR, exactly like _emit_dive - the artifact discipline is unchanged in export mode.
    for v in result.get("lint") or []:
        print(
            f"lint {v.get('severity', '')} {v.get('rule', '')}: {v.get('text', '')}",
            file=sys.stderr,
        )
    # Router-down guard: no prose means no file. Mirror _emit_dive's non-zero degradation but write
    # NOTHING to disk - a router-down run must never truncate an existing published dive. The note
    # distinguishes unconfigured from configured-but-silent (a timeout) - see no_prose_message.
    if not result.get("markdown"):
        print(deep_dive.no_prose_message(result), file=sys.stderr)
        return 1
    # The mdx body lives in the deep_dives row (the result dict carries only `markdown`), so read it
    # back by id. --out forces mdx upstream, so with prose present this is populated; the guard is
    # defensive.
    dive = store.get_dive(conn, result["dive_id"]) or {}
    mdx = dive.get("mdx")
    if not mdx:
        print(
            "deep-dive --out requires MDX output but none was rendered",
            file=sys.stderr,
        )
        return 1
    # An .mdx file ends in exactly one trailing newline.
    new_content = mdx.rstrip("\n") + "\n"

    out_path = pathlib.Path(args.out)
    if out_path.exists():
        old_content = out_path.read_text(encoding="utf-8")
        # The unified diff of published (old) vs generated (new) - stdout's whole payload in this mode.
        diff = difflib.unified_diff(
            old_content.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=str(out_path) + "  (published)",
            tofile=str(out_path) + "  (generated)",
        )
        sys.stdout.writelines(diff)
        if not args.force:
            print(f"refusing to overwrite {out_path} without --force", file=sys.stderr)
            return 1
        # --force: archive the SUPERSEDED (old) content BEFORE overwriting so a regeneration never
        # destroys the version it replaced. The archive lives under the target repo's docs/ (nearest
        # ancestor with a .git), else the target's own dir. The name is timestamped to the SECOND
        # (YYYY-MM-DD-HHMMSS) so it still sorts chronologically AND two regenerations on the same
        # calendar day do not collapse to one file; a same-second collision falls back to a -N suffix,
        # so no superseded version is ever overwritten in the repo.
        repo_root = _find_repo_root(out_path)
        archive_dir = (repo_root / "docs") if repo_root else out_path.parent
        archive_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        archive_path = archive_dir / f"deep-dive-{stamp}.md"
        collision = 2
        while archive_path.exists():
            archive_path = archive_dir / f"deep-dive-{stamp}-{collision}.md"
            collision += 1
        archive_path.write_text(old_content, encoding="utf-8")
        print(f"archived superseded version to {archive_path}", file=sys.stderr)
        out_path.write_text(new_content, encoding="utf-8")
        print(f"wrote {out_path} (overwrote existing)", file=sys.stderr)
        return 0
    # First export to this path: nothing is superseded, so no diff and no archive.
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(new_content, encoding="utf-8")
    print(f"wrote {out_path}", file=sys.stderr)
    return 0


def cmd_deep_dive(args: argparse.Namespace) -> int:
    """recon/draft/revise a project deep dive, or read/write its origin seed (deep_dive engine).

    Branches on the positional `target`: the literal `seed` reads or writes deep_dive_seeds;
    otherwise --revise / --recon / (default) draft drive deep_dive.revise/recon/draft. stdout carries
    ONLY the artifact; progress + lint + degradation notes go to stderr (progress is the stderr
    callback below).
    """
    conn = dbmod.connect(args.db)
    progress = lambda m: print(m, file=sys.stderr)  # noqa: E731 - a one-line stderr progress sink
    # --out writes an .mdx export, so it IMPLIES mdx: force the format BEFORE params + knob-overrides
    # are built, so BOTH the draft path and the revise path (whose _knob_overrides compares against
    # the default "md") render the mdx body that _export_dive reads back off the row. (recon/seed
    # ignore --out; the override is harmless for them - they never render an mdx export.)
    if args.out:
        args.format = "mdx"
    try:
        # ------------------------------------------------------- seed subcommand (read/write)
        if args.target == "seed":
            slug = args.slug
            if slug is None:
                print("error: `deep-dive seed` needs a project slug: deep-dive seed <slug>",
                      file=sys.stderr)
                return 2
            # WRITE path: --origin given -> upsert then READ IT BACK (the round-trip).
            if args.origin is not None:
                store.upsert_seed(
                    conn, slug,
                    visibility=args.visibility,
                    origin_note=args.origin,
                    must_include=args.must_include,
                    must_avoid=args.must_avoid,
                    updated_utc=datetime.now(timezone.utc).isoformat(),
                )
                conn.commit()
            seed = store.get_seed(conn, slug)
            if seed is None:
                print(f"(no seed on file for {slug})")
                return 0
            print(json.dumps(seed, indent=2) if args.json else _seed_card(seed))
            return 0

        # ------------------------------------------------------- revise an existing dive by id
        if args.revise is not None:
            result = deep_dive.revise(
                conn, args.revise, steer=args.steer,
                params_overrides=_knob_overrides(args),
                no_cache=args.no_cache, progress=progress,
            )
            conn.commit()
            # --out exports the dive to a file (diff to stdout); otherwise the artifact goes to stdout.
            return _export_dive(conn, args, result) if args.out else _emit_dive(args, result)

        # The typed knobs, common to recon + draft (visibility comes from the seed, not a flag).
        params = deep_dive.make_params(
            length=args.length, register=args.register, stack=args.stack,
            audience=args.audience, emphasis=args.emphasis, format=args.format,
        )
        slug = args.target
        seed = store.get_seed(conn, slug)
        if seed and seed.get("visibility"):
            params.visibility = seed["visibility"]

        # ------------------------------------------------------- recon (deterministic; no router)
        if args.recon:
            # --reuse PULLS the latest stored recon instead of running a fresh one (no dispatch, no
            # new row): a stored recon is cheap to reload and dear to regenerate. When none is on
            # file it degrades to a fresh recon with a stderr note, so `--recon --reuse` always yields
            # a recon. A plain `--recon` is the refresh (a fresh dispatch, a new row).
            if args.reuse:
                stored = deep_dive.load_recon(conn, slug)
                if stored is not None:
                    print(json.dumps(stored, indent=2) if args.json else _recon_card(stored))
                    return 0
                print(f"(no stored recon for {slug}; running a fresh recon)", file=sys.stderr)
            result = deep_dive.recon(
                conn, slug, params=params, no_cache=args.no_cache, progress=progress,
            )
            conn.commit()
            print(json.dumps(result, indent=2) if args.json else _recon_card(result))
            return 0

        # ------------------------------------------------------- draft (default)
        result = deep_dive.draft(
            conn, slug, params, steer=args.steer,
            since=args.since, until=args.until,
            no_cache=args.no_cache, progress=progress,
        )
        conn.commit()
        # --out exports the dive to a file (diff to stdout); otherwise the artifact goes to stdout.
        return _export_dive(conn, args, result) if args.out else _emit_dive(args, result)
    finally:
        conn.close()


# ------------------------------------------------------------------------------- argparse

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="worklog", description="Throughline Worklog CLI (docs/WORKFLOW.md Section 7)."
    )
    ap.add_argument(
        "--db", default=DEFAULT_DB,
        help=f"path to the worklog SQLite db (default: {DEFAULT_DB} in the current directory)",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    # --narrate (Phase 5 / ticket 25): opt-in prose summary via the api-router, off by default;
    # see _emit_narration. Added to every query subcommand so any of them can be narrated.
    p_recent = sub.add_parser("recent", help="active projects in the last N days")
    p_recent.add_argument("--days", type=int, default=14)
    p_recent.add_argument("--author", default="dan")
    p_recent.add_argument("--json", action="store_true")
    p_recent.add_argument("--narrate", action="store_true", help="append an api-router prose summary")
    p_recent.set_defaults(func=cmd_recent)

    p_project = sub.add_parser("project", help="one project's full history")
    p_project.add_argument("slug")
    p_project.add_argument("--by", choices=["day", "week", "month"], default="week")
    p_project.add_argument("--since", default=None)
    p_project.add_argument("--until", default=None)
    p_project.add_argument("--json", action="store_true")
    p_project.add_argument("--narrate", action="store_true", help="append an api-router prose summary")
    p_project.set_defaults(func=cmd_project)

    p_sim = sub.add_parser("simultaneous", help="per-bucket active projects + co-occurrence matrix")
    p_sim.add_argument("--by", choices=["day", "week", "month"], default="week")
    p_sim.add_argument("--since", default=None)
    p_sim.add_argument("--until", default=None)
    p_sim.add_argument("--json", action="store_true")
    p_sim.add_argument("--narrate", action="store_true", help="append an api-router prose summary")
    p_sim.set_defaults(func=cmd_simultaneous)

    p_hours = sub.add_parser("hours", help="the hours model output")
    p_hours.add_argument("--by", choices=["month", "project"], default="month")
    p_hours.add_argument("--project", default=None)
    p_hours.add_argument("--json", action="store_true")
    p_hours.add_argument("--narrate", action="store_true", help="append an api-router prose summary")
    p_hours.set_defaults(func=cmd_hours)

    p_timeline = sub.add_parser("timeline", help="gantt rows: project x day intensity")
    p_timeline.add_argument("--since", default=None)
    p_timeline.add_argument("--until", default=None)
    p_timeline.add_argument("--json", action="store_true")
    p_timeline.add_argument("--narrate", action="store_true", help="append an api-router prose summary")
    p_timeline.set_defaults(func=cmd_timeline)

    p_search = sub.add_parser("search", help="commits + tickets matching text")
    p_search.add_argument("text")
    p_search.add_argument("--json", action="store_true")
    p_search.add_argument("--narrate", action="store_true", help="append an api-router prose summary")
    p_search.set_defaults(func=cmd_search)

    p_harvest = sub.add_parser("harvest", help="run the configured harvesters")
    p_harvest.add_argument("--full", action="store_true")
    p_harvest.add_argument(
        "--sources", default=None,
        help="comma list: git, git_mirror, git_ssh, github, plane (default: all)",
    )
    p_harvest.add_argument(
        "--machines", default=None,
        help="comma list of machine names, passed through to git_ssh only",
    )
    p_harvest.set_defaults(func=cmd_harvest)

    # deep-dive (Plan A, brief 07): recon/draft/revise a project deep dive, or read/write its
    # origin seed. `target` is a project slug OR the literal `seed`; when it is `seed`, the
    # optional `slug` positional names the project. stdout is artifact-only (see cmd_deep_dive).
    p_dive = sub.add_parser(
        "deep-dive",
        help="recon/draft/revise a project deep dive, or read/write its origin seed",
    )
    p_dive.add_argument("target", help="a project slug, OR the literal 'seed'")
    p_dive.add_argument("slug", nargs="?", help="the project slug when target is 'seed'")
    p_dive.add_argument("--recon", action="store_true", help="a fast structured recon read, no draft")
    p_dive.add_argument("--reuse", action="store_true",
                        help="with --recon: pull the latest STORED recon instead of running a fresh "
                             "one (falls back to a fresh recon when none is stored)")
    p_dive.add_argument("--revise", type=int, default=None, metavar="ID",
                        help="revise an existing dive by id with a new --steer")
    p_dive.add_argument("--length", choices=["short", "medium", "long"], default="medium")
    p_dive.add_argument("--register", choices=["narrative", "balanced", "technical"],
                        default="balanced")
    p_dive.add_argument("--stack", choices=["hidden", "inline", "explicit"], default="inline")
    p_dive.add_argument("--audience", choices=["client", "recruiter", "peer"], default="client")
    p_dive.add_argument("--emphasis", default="", help="free text: what to foreground")
    p_dive.add_argument("--steer", default="", help="free text: the last, subordinate steer layer")
    p_dive.add_argument("--format", choices=["md", "mdx"], default="md")
    # Export (Plan D, brief 71): --out renders the dive's MDX to a file in the site repo's working
    # tree (implies --format mdx). When the target exists it prints a unified diff to stdout and
    # refuses to overwrite without --force; --force archives the superseded version to a timestamped
    # docs/deep-dive-YYYY-MM-DD-HHMMSS.md first. A dev-machine action - the hub never writes a dev tree.
    p_dive.add_argument("--out", default=None, metavar="PATH",
                        help="export the rendered MDX to PATH (implies --format mdx); prints a diff "
                             "and refuses to overwrite an existing target without --force")
    p_dive.add_argument("--force", action="store_true",
                        help="with --out, overwrite an existing target (archiving the superseded "
                             "version to a timestamped docs/deep-dive-YYYY-MM-DD-HHMMSS.md first)")
    p_dive.add_argument("--since", default=None)
    p_dive.add_argument("--until", default=None)
    p_dive.add_argument("--no-cache", action="store_true", help="skip the response-cache READ")
    p_dive.add_argument("--json", action="store_true", help="emit the raw result dict as JSON")
    # seed write flags (only used on the `seed` subcommand; --origin present => WRITE path).
    p_dive.add_argument("--origin", default=None,
                        help="on `seed <slug>`: write this origin_note (triggers the seed WRITE path)")
    p_dive.add_argument(
        "--visibility",
        choices=["public-live", "public-prototype", "private-active", "backlog"],
        default=None, help="on `seed <slug>`: the visibility to store",
    )
    p_dive.add_argument("--must-include", default=None, help="on `seed <slug>`: must-include steer text")
    p_dive.add_argument("--must-avoid", default=None, help="on `seed <slug>`: must-avoid steer text")
    p_dive.set_defaults(func=cmd_deep_dive)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        configmod.configure_ai()
    except (OSError, ValueError) as exc:
        ap.error(f"invalid Worklog configuration: {exc}")
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
