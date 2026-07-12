"""First-encounter baseline project profile (docs/WORKFLOW.md Section 9, ticket 52, 7.4).

When worklog first encounters a project - the first harvest whose corpus_fingerprint for that
project differs from the stored one - this module builds a distilled BASELINE PROFILE so every
downstream report starts from a factual foundation instead of hallucinating one. Two halves:

  1. DETERMINISTIC extraction (no LLM, pure over DB rows): the language mix (repos.primary_language
     + repo_files.lang counts), parsed manifest dependencies (package.json / requirements.txt /
     go.mod / pyproject.toml / cargo.toml / *.csproj), a top-level directory-structure sketch, the
     repo list + remotes, first/last commit dates, and ticket/PR counts. Every extractor is
     best-effort: a malformed manifest yields no deps rather than raising.
  2. ONE api-router smart-tier dispatch distills the README + top-value-ranked docs (the 7.1 doc
     ranking) into SHORT profile prose (what it is, domain, architecture shape, notable subsystems).
     SAME degradation contract as the report agent (6.9): the transport is report_agent._dispatch /
     report_agent._resolve_router, so a router that is unconfigured/unreachable simply yields no
     prose - the profile is then the deterministic half only, and NOTHING here ever raises.

corpus_fingerprint = sha256 over the project's non-excluded repo_files (repo_id:path:blob_sha,
sorted) plus its commit high-water (max authored_utc), so refresh is incremental + idempotent: an
unchanged project regenerates NOTHING and makes ZERO api-router calls on re-harvest (the
fingerprint gate). coverage_json is the graceful found-vs-missing record (readme found, docs count,
manifests found, commit bodies, file source mirror|ssh|none) so reports can SAY "profile built
without README" rather than fabricating.

Generation runs at the END of a harvest (worklog/cli.py cmd_harvest + worklog/web.py _run_harvest),
wrapped so a profile failure can never fail the harvest. ASCII only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import tomllib
from datetime import datetime, timezone

from . import report
from . import report_agent
from .query import _rows

_log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 60.0
_PROFILE_MAX_TOKENS = 1024

# Bounds so a pathological project cannot produce an unbounded profile.
_MAX_DEPS = 40
_MAX_LANGS = 12
_MAX_DIRS = 20
_MAX_REPOS = 20
_MAX_DOCS_CHARS = 12000  # doc text fed to the distillation model
_MAX_DESC_CHARS = 400

_PROFILE_SYSTEM = (
    "You write a SHORT, factual baseline profile of ONE software project for an internal "
    "knowledge base that later grounds portfolio reports. Using ONLY the deterministic facts and "
    "documentation text provided below, describe: what the project IS and the problem it "
    "addresses; its domain; the shape of its architecture; and any notable subsystems or "
    "components. Ground every claim ONLY in the provided text - never invent features, "
    "technologies, integrations, dates, or metrics, and state a number only if it appears in the "
    "text. Voice: plain declarative sentences, technical specifics over adjectives, no marketing "
    "language. Banned words: cutting-edge, seamless, seamlessly, robust, leverage, leveraging, "
    "state-of-the-art, innovative, game-changing, world-class, best-in-class, revolutionary, "
    "passionate, synergy. Return a few short markdown PARAGRAPHS only: no headings, no tables, "
    "and no bullet lists."
)


# --------------------------------------------------------------------------- DB loaders


def _nonexcluded_repos(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """The project's NON-excluded repos with their names + remotes (fork/vendored dropped)."""
    return _rows(
        conn,
        "SELECT repo_id, canonical_name, github_full_name, remote_url, primary_language "
        "FROM repos WHERE project_slug = ? AND is_excluded = 0 ORDER BY repo_id",
        (slug,),
    )


def _project_repo_files(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """repo_files rows for the project's non-excluded repos (path/blob_sha/lang/content/is_doc)."""
    return _rows(
        conn,
        "SELECT rf.repo_id, rf.path, rf.blob_sha, rf.lang, rf.content, rf.is_doc "
        "FROM repo_files rf JOIN repos r ON r.repo_id = rf.repo_id "
        "WHERE r.project_slug = ? AND r.is_excluded = 0",
        (slug,),
    )


# ------------------------------------------------------------------------- fingerprint


def compute_fingerprint(conn: sqlite3.Connection, slug: str) -> str:
    """sha256 over the project's input corpus identity: the SORTED non-excluded repo_files
    (repo_id:path:blob_sha) plus the commit high-water (max authored_utc, or a stable token when
    there are none). Deterministic and stable across runs when nothing changed, so an unchanged
    project's fingerprint equals the stored one and refresh_profile short-circuits with no LLM."""
    files = _rows(
        conn,
        "SELECT rf.repo_id, rf.path, rf.blob_sha FROM repo_files rf "
        "JOIN repos r ON r.repo_id = rf.repo_id "
        "WHERE r.project_slug = ? AND r.is_excluded = 0",
        (slug,),
    )
    parts = sorted(
        f"{f.get('repo_id') or ''}:{f.get('path') or ''}:{f.get('blob_sha') or ''}" for f in files
    )
    hw = conn.execute(
        "SELECT MAX(authored_utc) FROM v_dan_commits WHERE project_slug = ?", (slug,)
    ).fetchone()[0]
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\n")
    h.update(b"\x00")
    h.update((hw or "no-commits").encode("utf-8"))
    return h.hexdigest()


# --------------------------------------------------------------- manifest dependency parse
# Greenfield: no existing dependency parser to reuse. Each parser is best-effort - a malformed
# manifest raises inside the parser and the caller swallows it (the manifest KIND is still recorded
# as "found" for coverage, it just contributes no deps).

_REQ_SPLIT = re.compile(r"[=<>~!\[\s;]")
_CSPROJ_RE = re.compile(r'PackageReference\s+Include="([^"]+)"', re.I)


def _basename(path: str) -> str:
    return str(path or "").replace("\\", "/").rsplit("/", 1)[-1].lower()


def _manifest_kind(path: str) -> str | None:
    """The manifest kind for a repo_files path, or None if it is not a recognized manifest."""
    base = _basename(path)
    if base == "package.json":
        return "package.json"
    if base == "requirements.txt":
        return "requirements.txt"
    if base == "go.mod":
        return "go.mod"
    if base == "pyproject.toml":
        return "pyproject.toml"
    if base == "cargo.toml":
        return "cargo.toml"
    if base.endswith(".csproj"):
        return "csproj"
    return None


def _dep_name(spec: str) -> str:
    """The bare package name from a PEP 508 / requirements spec (drop version + extras + markers)."""
    return _REQ_SPLIT.split(str(spec).strip(), 1)[0].strip()


def _parse_package_json(text: str) -> list[str]:
    data = json.loads(text)
    out: list[str] = []
    for key in ("dependencies", "devDependencies"):
        section = data.get(key)
        if isinstance(section, dict):
            out.extend(section.keys())
    return out


def _parse_requirements(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("-"):
            continue
        name = _dep_name(s)
        if name:
            out.append(name)
    return out


def _parse_go_mod(text: str) -> list[str]:
    out: list[str] = []
    in_block = False
    for line in text.splitlines():
        s = line.strip()
        if in_block:
            if s.startswith(")"):
                in_block = False
                continue
            tok = s.split()[0] if s.split() else ""
            if tok and not tok.startswith("//"):
                out.append(tok)
            continue
        if s.startswith("require (") or s == "require(":
            in_block = True
            continue
        if s.startswith("require "):
            rest = s[len("require "):].strip().split()
            if rest:
                out.append(rest[0])
    return out


def _parse_pyproject(text: str) -> list[str]:
    data = tomllib.loads(text)
    out: list[str] = []
    project = data.get("project")
    if isinstance(project, dict):
        deps = project.get("dependencies")
        if isinstance(deps, list):
            out.extend(_dep_name(d) for d in deps)
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    if isinstance(poetry, dict):
        pdeps = poetry.get("dependencies")
        if isinstance(pdeps, dict):
            out.extend(k for k in pdeps.keys() if k.lower() != "python")
    return [x for x in out if x]


def _parse_cargo(text: str) -> list[str]:
    data = tomllib.loads(text)
    deps = data.get("dependencies")
    return list(deps.keys()) if isinstance(deps, dict) else []


def _parse_csproj(text: str) -> list[str]:
    return _CSPROJ_RE.findall(text)


_MANIFEST_PARSERS = {
    "package.json": _parse_package_json,
    "requirements.txt": _parse_requirements,
    "go.mod": _parse_go_mod,
    "pyproject.toml": _parse_pyproject,
    "cargo.toml": _parse_cargo,
    "csproj": _parse_csproj,
}


def _extract_dependencies(repo_files: list[dict]) -> tuple[list[str], list[str]]:
    """(deduped dep names capped to _MAX_DEPS, sorted manifest kinds found). Best-effort: a
    manifest whose parse raises still counts as FOUND (for coverage), it just adds no deps."""
    kinds_found: set[str] = set()
    deps: list[str] = []
    seen: set[str] = set()
    for f in repo_files:
        kind = _manifest_kind(f.get("path") or "")
        if kind is None:
            continue
        kinds_found.add(kind)
        try:
            names = _MANIFEST_PARSERS[kind](f.get("content") or "")
        except Exception:  # noqa: BLE001 - a malformed manifest must never raise
            names = []
        for n in names:
            n = (n or "").strip()
            if n and n.lower() not in seen:
                seen.add(n.lower())
                deps.append(n)
    return deps[:_MAX_DEPS], sorted(kinds_found)


# --------------------------------------------------------------- other deterministic extractors


def _language_mix(repos: list[dict], repo_files: list[dict]) -> tuple[list[tuple], list[str]]:
    """(ordered [(lang, file_count), ...] from repo_files.lang, distinct repo primary_languages)."""
    counts: dict[str, int] = {}
    for f in repo_files:
        lang = (f.get("lang") or "").strip()
        if lang:
            counts[lang] = counts.get(lang, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:_MAX_LANGS]
    primary = sorted(
        {(r.get("primary_language") or "").strip() for r in repos if (r.get("primary_language") or "").strip()}
    )
    return ordered, primary


def _structure_sketch(repo_files: list[dict]) -> list[tuple]:
    """Top-level directories from repo_files paths + file counts, most-populated first."""
    counts: dict[str, int] = {}
    for f in repo_files:
        path = (f.get("path") or "").replace("\\", "/")
        top = path.split("/", 1)[0] if "/" in path else "(root)"
        counts[top] = counts.get(top, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:_MAX_DIRS]


def _repo_descriptors(repos: list[dict]) -> list[dict]:
    out: list[dict] = []
    for r in repos:
        name = r.get("canonical_name") or r.get("github_full_name") or r.get("repo_id")
        remote = r.get("remote_url") or r.get("github_full_name")
        out.append({"name": name, "remote": remote})
    return out


def _collect_facts(conn: sqlite3.Connection, slug: str, repos: list[dict],
                   repo_files: list[dict]) -> dict:
    """The deterministic facts bundle - pure over DB rows, every field best-effort."""
    disp = conn.execute(
        "SELECT display_name FROM projects WHERE project_slug = ?", (slug,)
    ).fetchone()
    display_name = (disp[0] if disp and disp[0] else slug)

    deps, manifests_found = _extract_dependencies(repo_files)
    lang_counts, primary_languages = _language_mix(repos, repo_files)
    structure = _structure_sketch(repo_files)

    dates = conn.execute(
        "SELECT MIN(authored_date_local), MAX(authored_date_local) "
        "FROM v_dan_commits WHERE project_slug = ?",
        (slug,),
    ).fetchone()
    first_commit, last_commit = (dates[0], dates[1]) if dates else (None, None)

    ticket_count = conn.execute(
        "SELECT COUNT(*) FROM plane_tickets WHERE project_slug = ?", (slug,)
    ).fetchone()[0]

    repo_ids = [r.get("repo_id") for r in repos if r.get("repo_id")]
    pr_count = 0
    if repo_ids:
        placeholders = ",".join("?" for _ in repo_ids)
        pr_count = conn.execute(
            f"SELECT COUNT(*) FROM github_prs WHERE repo_id IN ({placeholders})",
            tuple(repo_ids),
        ).fetchone()[0]

    return {
        "slug": slug,
        "display_name": display_name,
        "dependencies": deps,
        "manifests_found": manifests_found,
        "lang_counts": lang_counts,
        "primary_languages": primary_languages,
        "structure": structure,
        "repos": _repo_descriptors(repos),
        "first_commit": first_commit,
        "last_commit": last_commit,
        "ticket_count": ticket_count,
        "pr_count": pr_count,
    }


# --------------------------------------------------------------------- coverage + sources


def _has_readme(repo_files: list[dict]) -> bool:
    return any(_basename(f.get("path") or "").startswith("readme") for f in repo_files)


def _file_source(repo_files: list[dict]) -> str:
    """mirror | ssh | none, inferred from the repo_ids that actually carry files (local:% = ssh)."""
    if not repo_files:
        return "none"
    repo_ids = {str(f.get("repo_id") or "") for f in repo_files}
    if any(not rid.startswith("local:") for rid in repo_ids):
        return "mirror"
    return "ssh"


def _collect_coverage(conn: sqlite3.Connection, slug: str, repo_files: list[dict],
                      manifests_found: list[str]) -> dict:
    """The graceful found-vs-missing record so reports can SAY what was unavailable."""
    docs_count = sum(1 for f in repo_files if f.get("is_doc"))
    commit_bodies = conn.execute(
        "SELECT COUNT(*) FROM v_dan_commits d JOIN commits c ON c.sha = d.sha "
        "WHERE d.project_slug = ? AND c.body IS NOT NULL AND TRIM(c.body) != ''",
        (slug,),
    ).fetchone()[0] > 0
    return {
        "readme_found": _has_readme(repo_files),
        "docs_count": docs_count,
        "manifests_found": list(manifests_found),
        "commit_bodies": bool(commit_bodies),
        "file_source": _file_source(repo_files),
    }


def _collect_sources(repo_files: list[dict]) -> tuple[list[str], str]:
    """(doc paths fed to the model, the concatenated doc text capped to _MAX_DOCS_CHARS).

    Docs are the is_doc rows (plus a README even if it was not flagged), ranked by the 7.1 doc
    value ordering (README -> architecture/design/overview -> other docs -> AGENTS/CLAUDE ->
    changelog) via report._doc_subrank, so the README and architecture docs win the budget.
    """
    docs = [f for f in repo_files if f.get("is_doc")]
    if not _has_readme(docs):
        for f in repo_files:
            if _basename(f.get("path") or "").startswith("readme") and f not in docs:
                docs.append(f)
    docs.sort(key=lambda f: (report._doc_subrank(f.get("path") or ""), f.get("path") or ""))

    sources: list[str] = []
    chunks: list[str] = []
    used = 0
    for f in docs:
        content = f.get("content") or ""
        if not content.strip():
            continue
        path = f.get("path") or ""
        remaining = _MAX_DOCS_CHARS - used
        if remaining <= 0:
            break
        piece = content[:remaining]
        chunks.append(f"[doc: {path}]\n{piece}")
        used += len(piece)
        sources.append(path)
    return sources, "\n\n".join(chunks)


# ------------------------------------------------------------------------- distillation


def _distill_content(facts: dict, docs_text: str) -> str:
    """The user content for the distillation dispatch: a compact facts block + the doc text."""
    lang_bits = ", ".join(f"{l} ({n})" for l, n in (facts.get("lang_counts") or []))
    deps = ", ".join(facts.get("dependencies") or [])
    dirs = ", ".join(f"{d}/" for d, _ in (facts.get("structure") or []))
    lines = [
        f"Project: {facts.get('display_name')} (slug: {facts.get('slug')})",
        f"Languages: {lang_bits or 'unknown'}",
        f"Key dependencies: {deps or 'none parsed'}",
        f"Top-level directories: {dirs or 'unknown'}",
        f"Commit span: {facts.get('first_commit') or 'unknown'} to {facts.get('last_commit') or 'unknown'}",
        "",
        "Documentation (README + top-ranked docs - ground the profile ONLY in the text below):",
        "",
        docs_text,
    ]
    return "\n".join(lines)


def _distill_prose(facts: dict, docs_text: str, *, url, key, tier, fetch, timeout) -> str | None:
    """One api-router smart-tier dispatch distilling the docs into profile prose, or None.

    Returns None (deterministic half only) when there is nothing to distill (no doc text), when
    the router is unconfigured/unreachable, or on ANY dispatch failure - never raises.
    """
    if not docs_text.strip():
        return None
    content = _distill_content(facts, docs_text)
    try:
        return report_agent._dispatch(
            _PROFILE_SYSTEM, content,
            url=url, key=key, tier=tier, fetch=fetch,
            timeout=timeout, max_tokens=_PROFILE_MAX_TOKENS,
        )
    except Exception as e:  # noqa: BLE001 - a router failure must never break the profile
        _log.warning("profile: distillation dispatch failed: %s", e)
        return None


# ----------------------------------------------------------------------- render + describe


def _coverage_sentence(coverage: dict) -> str:
    """A human coverage line naming what was unavailable (surfaced in profile_md + reports)."""
    fs = coverage.get("file_source") or "none"
    missing: list[str] = []
    if not coverage.get("readme_found"):
        missing.append("README")
    if not coverage.get("commit_bodies"):
        missing.append("commit message bodies")
    if not coverage.get("manifests_found"):
        missing.append("dependency manifests")
    if missing:
        return f"Profile built without {', '.join(missing)} (file source: {fs})."
    return f"Profile built with README, docs, and manifests (file source: {fs})."


def _deterministic_oneliner(facts: dict) -> str:
    """The deterministic per-project one-liner - also the description fallback when no prose."""
    name = facts.get("display_name") or facts.get("slug")
    langs = ", ".join(l for l, _ in (facts.get("lang_counts") or [])[:3])
    if not langs:
        langs = ", ".join((facts.get("primary_languages") or [])[:3])
    n_repos = len(facts.get("repos") or [])
    lang_part = f"{langs} " if langs else ""
    repo_part = f" across {n_repos} repo(s)" if n_repos else ""
    return f"{name}: {lang_part}project{repo_part}.".replace("  ", " ")


def _short_description(facts: dict, prose: str | None) -> str:
    """Short projects.description: the prose's first paragraph, else the deterministic one-liner."""
    if prose and prose.strip():
        para = " ".join(prose.strip().split("\n\n", 1)[0].split())
        if para:
            return para[:_MAX_DESC_CHARS]
    return _deterministic_oneliner(facts)


def render_profile_md(facts: dict, prose: str | None, coverage: dict) -> str:
    """Assemble the stored markdown: a deterministic facts section, the distilled prose when
    present, and a coverage note of what was unavailable."""
    name = facts.get("display_name") or facts.get("slug")
    lines = [f"## {name} - baseline profile", ""]

    lang_counts = facts.get("lang_counts") or []
    if lang_counts:
        langs = ", ".join(f"{l} ({n})" for l, n in lang_counts)
        lines.append(f"- **Languages:** {langs}")
    primary = facts.get("primary_languages") or []
    if primary:
        lines.append(f"- **Primary languages:** {', '.join(primary)}")
    deps = facts.get("dependencies") or []
    if deps:
        kinds = facts.get("manifests_found") or []
        src = f" (from {', '.join(kinds)})" if kinds else ""
        lines.append(f"- **Key dependencies:** {', '.join(deps)}{src}")
    repos = facts.get("repos") or []
    if repos:
        rendered = [
            f"{r['name']} ({r['remote']})" if r.get("remote") else str(r.get("name"))
            for r in repos[:_MAX_REPOS]
        ]
        lines.append(f"- **Repositories:** {'; '.join(rendered)}")
    structure = facts.get("structure") or []
    if structure:
        lines.append("- **Structure:** " + ", ".join(f"{d}/ ({n})" for d, n in structure))
    first, last = facts.get("first_commit"), facts.get("last_commit")
    if first or last:
        lines.append(f"- **Commit span:** {first or 'unknown'} to {last or 'unknown'}")
    lines.append(
        f"- **Tickets:** {facts.get('ticket_count', 0)}; "
        f"**Pull requests:** {facts.get('pr_count', 0)}"
    )

    if prose and prose.strip():
        lines += ["", prose.strip()]

    lines += ["", "_" + _coverage_sentence(coverage) + "_"]
    return "\n".join(lines)


# ------------------------------------------------------------------------------ public API


def refresh_profile(
    conn: sqlite3.Connection,
    slug: str,
    *,
    fetch=None,
    apirouter_url: str | None = None,
    apirouter_key: str | None = None,
    tier: str | None = None,
    env_path=None,
    timeout: float = DEFAULT_TIMEOUT,
    now_utc: str | None = None,
    force: bool = False,
) -> str:
    """Regenerate one project's baseline profile IFF its corpus_fingerprint changed.

    Control flow: compute the fingerprint; if it equals the stored project_profiles fingerprint
    and not `force`, return "unchanged" and make NO api-router call (the idempotence gate).
    Otherwise build the deterministic facts + optional distilled prose, UPSERT the project_profiles
    row (generated_utc=now_utc), and UPDATE projects.description with a short description derived
    from the profile. Wrapped so it NEVER raises: any unexpected failure logs and returns "error".
    Returns one of "generated" / "unchanged" / "error".
    """
    try:
        fingerprint = compute_fingerprint(conn, slug)
        stored = conn.execute(
            "SELECT corpus_fingerprint FROM project_profiles WHERE project_slug = ?", (slug,)
        ).fetchone()
        if stored is not None and stored[0] == fingerprint and not force:
            return "unchanged"

        # Resolve the router only now that we know we will (attempt to) dispatch - so an unchanged
        # project never even reads the env. Falls back to the hub .env (report_agent._resolve_router).
        url, key, resolved_tier = report_agent._resolve_router(
            apirouter_url, apirouter_key, tier, env_path
        )

        repos = _nonexcluded_repos(conn, slug)
        repo_files = _project_repo_files(conn, slug)
        facts = _collect_facts(conn, slug, repos, repo_files)
        sources, docs_text = _collect_sources(repo_files)
        coverage = _collect_coverage(conn, slug, repo_files, facts["manifests_found"])
        prose = _distill_prose(
            facts, docs_text, url=url, key=key, tier=resolved_tier, fetch=fetch, timeout=timeout
        )
        profile_md = render_profile_md(facts, prose, coverage)
        now = now_utc or datetime.now(timezone.utc).isoformat()

        with conn:
            conn.execute(
                "INSERT INTO project_profiles(project_slug, generated_utc, corpus_fingerprint, "
                "profile_md, sources_json, coverage_json) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(project_slug) DO UPDATE SET generated_utc=excluded.generated_utc, "
                "corpus_fingerprint=excluded.corpus_fingerprint, profile_md=excluded.profile_md, "
                "sources_json=excluded.sources_json, coverage_json=excluded.coverage_json",
                (slug, now, fingerprint, profile_md, json.dumps(sources), json.dumps(coverage)),
            )
            desc = _short_description(facts, prose)
            if desc:
                conn.execute(
                    "UPDATE projects SET description = ? WHERE project_slug = ?", (desc, slug)
                )
        return "generated"
    except Exception as e:  # noqa: BLE001 - a profile failure must NEVER fail the harvest
        _log.warning("profile: refresh_profile(%s) failed: %s", slug, e)
        return "error"


def refresh_all(
    conn: sqlite3.Connection,
    *,
    fetch=None,
    apirouter_url: str | None = None,
    apirouter_key: str | None = None,
    tier: str | None = None,
    env_path=None,
    timeout: float = DEFAULT_TIMEOUT,
    now_utc: str | None = None,
) -> dict:
    """Run refresh_profile over every project; return a {generated, unchanged, error} summary.
    Never raises - a listing failure returns the zeroed summary, and each per-project call is
    already guarded."""
    summary = {"generated": 0, "unchanged": 0, "error": 0}
    try:
        slugs = [
            r[0]
            for r in conn.execute("SELECT project_slug FROM projects ORDER BY project_slug").fetchall()
        ]
    except sqlite3.Error as e:
        _log.warning("profile: refresh_all could not list projects: %s", e)
        return summary
    for slug in slugs:
        result = refresh_profile(
            conn, slug, fetch=fetch, apirouter_url=apirouter_url, apirouter_key=apirouter_key,
            tier=tier, env_path=env_path, timeout=timeout, now_utc=now_utc,
        )
        summary[result] = summary.get(result, 0) + 1
    return summary
