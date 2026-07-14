"""Shared write helpers used by every harvester so they produce IDENTICAL repo rows.

The critical invariant: the same repo (by remote, or by root when local-only) must upsert
to the same repo_id and the same project_slug/is_excluded regardless of which harvester saw
it, so union-by-SHA collapses clones correctly. Ticket 43 extends the same invariant to
repo_files: upsert_repo_file is the single writer both the mirror snapshot and the SSH
file-fetch go through, so a file row is identical regardless of transport.
"""

from __future__ import annotations

from . import identity
from . import profile
from . import resolve


def get_config(conn, key, default=None):
    """Generic read of the config(key TEXT PRIMARY KEY, value TEXT) table (present since 0001).

    Returns the stored value for `key`, or `default` if the key is absent. This is the single
    generic accessor - repo_meta below still reads its one hard-coded key inline for the
    harvesters, but callers that need an arbitrary config value (e.g. report_agent's char-budget
    knobs, ticket 49) go through here. No coercion: the value is returned as its stored TEXT.
    """
    row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    return row[0] if row is not None else default


def repo_meta(conn) -> dict:
    """Reference data the harvesters need to upsert a repo, loaded from seeded tables/config."""
    shared = conn.execute(
        "SELECT value FROM config WHERE key='shared_root_collision'").fetchone()
    shared_roots = tuple(s.strip() for s in (shared[0].split(",") if shared else []) if s.strip())
    return {
        "resolver": [(p, s) for p, s in conn.execute(
            "SELECT pattern, project_slug FROM repo_resolver")],
        "excludes": [r[0] for r in conn.execute("SELECT pattern FROM repo_exclude")],
        "families": dict(conn.execute("SELECT project_slug, family FROM projects")),
        "shared_roots": shared_roots,
    }


def upsert_repo(conn, remote_url, root_commit=None, rel_path=None, github_full_name=None,
                is_fork=None, primary_language=None, meta=None) -> str:
    """Insert/refresh a repos row and return its repo_id (remote-first, local:<root> fallback).

    rel_path (src-relative path on a dev machine) helps resolve/exclude LOCAL-only repos by
    name even when they have no remote (e.g. survey-smoketest7) and disambiguates the Loomwork
    shared root. Enrichment columns are only overwritten when a non-None value is supplied, so
    a later harvester never clobbers them.
    """
    meta = meta if meta is not None else repo_meta(conn)
    resolver, excludes, families = meta["resolver"], meta["excludes"], meta["families"]
    repo_id = identity.repo_id_for(remote_url, root_commit, rel_path=rel_path,
                                   shared_roots=meta.get("shared_roots", ()))
    if repo_id is None:
        raise ValueError(f"cannot derive repo_id (no remote, no root): {remote_url!r}")
    name = identity.canonical_name(remote_url, fallback=rel_path)
    slug = resolve.resolve_project(name, rel_path, resolver)
    excluded = 1 if resolve.is_excluded(name, rel_path, excludes) else 0
    family = families.get(slug) if slug else None
    conn.execute(
        "INSERT INTO repos(repo_id, remote_url, root_commit, github_full_name, "
        "canonical_name, project_slug, family, primary_language, is_fork, is_excluded) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(repo_id) DO UPDATE SET "
        "  remote_url=COALESCE(excluded.remote_url, repos.remote_url), "
        "  root_commit=COALESCE(excluded.root_commit, repos.root_commit), "
        "  github_full_name=COALESCE(excluded.github_full_name, repos.github_full_name), "
        "  canonical_name=COALESCE(excluded.canonical_name, repos.canonical_name), "
        "  project_slug=excluded.project_slug, "
        "  family=excluded.family, "
        "  primary_language=COALESCE(excluded.primary_language, repos.primary_language), "
        "  is_fork=COALESCE(excluded.is_fork, repos.is_fork), "
        "  is_excluded=excluded.is_excluded",
        (repo_id, remote_url, root_commit, github_full_name, name, slug, family,
         primary_language, is_fork, excluded),
    )
    return repo_id


def upsert_repo_file(conn, repo_id, path, blob_sha, size, lang, content, is_doc,
                     updated_utc) -> None:
    """Insert/refresh one repo_files row keyed on (repo_id, path).

    The SINGLE writer for repo_files (ticket 43): the mirror snapshot
    (harvest_git_mirror.snapshot_repo_files) and the SSH file-fetch for local-only repos
    (harvest_git_ssh.fetch_repo_files) both go through here, so a file harvested over
    either transport produces an IDENTICAL row - same columns, same ON CONFLICT refresh.
    """
    conn.execute(
        "INSERT INTO repo_files(repo_id, path, blob_sha, size, lang, content, "
        "is_doc, updated_utc) VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(repo_id, path) DO UPDATE SET "
        "blob_sha=excluded.blob_sha, size=excluded.size, lang=excluded.lang, "
        "content=excluded.content, is_doc=excluded.is_doc, updated_utc=excluded.updated_utc",
        (repo_id, path, blob_sha, size, lang, content, 1 if is_doc else 0, updated_utc),
    )


# ------------------------------------------------------------------- deep-dive seeds + history
# The origin seed (deep_dive_seeds) is the durable, hand-authored input for a project's dives;
# deep_dives is the append-only log of every dive ever produced (nothing here mutates a dive in
# place). Rows come back as plain dicts so callers/tests are decoupled from sqlite3.Row. See
# worklog/migrations/0011_deep_dives.sql for the table/column contract.


def get_seed(conn, slug) -> dict | None:
    """The deep_dive_seeds row for a project as a plain dict, or None if no seed exists."""
    row = conn.execute(
        "SELECT project_slug, visibility, origin_note, must_include, must_avoid, updated_utc "
        "FROM deep_dive_seeds WHERE project_slug = ?",
        (slug,),
    ).fetchone()
    return dict(row) if row is not None else None


def upsert_seed(conn, slug, *, visibility=None, origin_note=None, must_include=None,
                must_avoid=None, updated_utc=None) -> None:
    """Insert or replace a project's ONE origin seed, keyed on project_slug.

    Every supplied field is written verbatim (INSERT ... ON CONFLICT(project_slug) DO UPDATE sets
    each column from the excluded row), so the seed is the single hand-authored record that
    survives across regenerations. Keyword-only fields make a partial call read clearly at the
    call site; passing None stores NULL for that column.
    """
    conn.execute(
        "INSERT INTO deep_dive_seeds(project_slug, visibility, origin_note, must_include, "
        "must_avoid, updated_utc) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(project_slug) DO UPDATE SET "
        "visibility=excluded.visibility, origin_note=excluded.origin_note, "
        "must_include=excluded.must_include, must_avoid=excluded.must_avoid, "
        "updated_utc=excluded.updated_utc",
        (slug, visibility, origin_note, must_include, must_avoid, updated_utc),
    )


def insert_dive(conn, slug, *, created_utc=None, kind=None, parent_id=None, params_json=None,
                steer=None, prompt_version=None, corpus_fingerprint=None, markdown=None,
                mdx=None, lint_json=None, narrated=0) -> int:
    """Append one deep_dives row (the log is append-only) and return its new autoincrement id.

    corpus_fingerprint should be the project's corpus fingerprint AT GENERATION TIME (from
    profile.compute_fingerprint) so dive_is_stale can later detect corpus drift; narrated is
    stored as 0/1.
    """
    cur = conn.execute(
        "INSERT INTO deep_dives(project_slug, created_utc, kind, parent_id, params_json, steer, "
        "prompt_version, corpus_fingerprint, markdown, mdx, lint_json, narrated) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (slug, created_utc, kind, parent_id, params_json, steer, prompt_version,
         corpus_fingerprint, markdown, mdx, lint_json, 1 if narrated else 0),
    )
    return cur.lastrowid


def get_dive(conn, dive_id) -> dict | None:
    """One deep_dives row by id as a plain dict, or None if there is no such dive."""
    row = conn.execute("SELECT * FROM deep_dives WHERE id = ?", (dive_id,)).fetchone()
    return dict(row) if row is not None else None


def latest_dive(conn, slug, *, kinds=None) -> dict | None:
    """The newest dive for a project (created_utc DESC, id DESC) as a plain dict, or None.

    `kinds`, when given, is an iterable of kinds (e.g. ("draft", "revision")) to restrict the
    search to - the newest row of one of those kinds. This is how a caller asks for the latest
    actual DIVE (draft/revision) as opposed to the latest RECON row, since both share this table
    (kind recon|draft|revision). kinds=None (the default) means any kind, preserving the original
    "newest row for this project" behavior.
    """
    sql = "SELECT * FROM deep_dives WHERE project_slug = ?"
    args: list = [slug]
    kinds = list(kinds) if kinds else None
    if kinds:
        sql += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
        args.extend(kinds)
    sql += " ORDER BY created_utc DESC, id DESC LIMIT 1"
    row = conn.execute(sql, tuple(args)).fetchone()
    return dict(row) if row is not None else None


def list_dives(conn, slug) -> list[dict]:
    """The full version history for a project, newest first, as plain dicts."""
    rows = conn.execute(
        "SELECT * FROM deep_dives WHERE project_slug = ? ORDER BY created_utc DESC, id DESC",
        (slug,),
    ).fetchall()
    return [dict(r) for r in rows]


def dive_is_stale(conn, dive) -> bool:
    """True iff the dive was written against a corpus that has since MOVED.

    Accepts a dive dict (as returned by get_dive/latest_dive/list_dives). Compares the dive's
    stored corpus_fingerprint against profile.compute_fingerprint(conn, dive['project_slug']),
    the project's CURRENT fingerprint. A dive with a NULL/empty stored fingerprint is reported
    stale: without a fingerprint its currency cannot be proven.
    """
    stored = dive.get("corpus_fingerprint")
    if not stored:
        return True
    return stored != profile.compute_fingerprint(conn, dive.get("project_slug"))
