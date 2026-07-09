"""Seed the reference tables from worklog.toml (Section 4 seed data - do NOT re-derive).

Populates authors, projects, repo_resolver, repo_exclude, machines, and the config table
(hours factors + local tz). Idempotent: every write is an upsert, so re-seeding after a
worklog.toml edit converges the db without duplicates.
"""

from __future__ import annotations

import sqlite3

from . import config as configmod


def seed(conn: sqlite3.Connection, cfg: dict | None = None) -> dict[str, int]:
    """Seed all reference tables from cfg (a parsed worklog.toml). Returns row counts."""
    if cfg is None:
        cfg = configmod.load()
    counts: dict[str, int] = {}
    with conn:
        counts["authors"] = _seed_authors(conn, cfg)
        counts["projects"] = _seed_projects(conn, cfg)
        counts["repo_resolver"] = _seed_resolver(conn, cfg)
        counts["repo_exclude"] = _seed_exclude(conn, cfg)
        counts["machines"] = _seed_machines(conn, cfg)
        counts["config"] = _seed_config(conn, cfg)
    return counts


def _seed_authors(conn: sqlite3.Connection, cfg: dict) -> int:
    authors = cfg.get("authors", {}) or {}
    primary_emails = authors.get("primary_emails", []) or []
    primary_names = authors.get("primary_names", []) or []
    primary_name = primary_names[0] if primary_names else "Dan Richardson"
    collab_emails = authors.get("collaborator_emails", []) or []
    collab_names = authors.get("collaborator_names", []) or []

    n = 0
    for email in primary_emails:
        conn.execute(
            "INSERT OR REPLACE INTO authors(email, canonical_name, is_primary) VALUES (?,?,1)",
            (email.lower(), primary_name),
        )
        n += 1
    for i, email in enumerate(collab_emails):
        name = collab_names[i] if i < len(collab_names) else email
        conn.execute(
            "INSERT OR REPLACE INTO authors(email, canonical_name, is_primary) VALUES (?,?,0)",
            (email.lower(), name),
        )
        n += 1
    return n


def _seed_projects(conn: sqlite3.Connection, cfg: dict) -> int:
    n = 0
    for proj in cfg.get("projects", []) or []:
        slug = proj["slug"]
        conn.execute(
            "INSERT OR REPLACE INTO projects(project_slug, display_name, family, description, status) "
            "VALUES (?,?,?,?,?)",
            (slug, slug, proj.get("family"), None, "active"),
        )
        n += 1
    return n


def _seed_resolver(conn: sqlite3.Connection, cfg: dict) -> int:
    n = 0
    for proj in cfg.get("projects", []) or []:
        slug = proj["slug"]
        for pattern in proj.get("repos", []) or []:
            conn.execute(
                "INSERT OR REPLACE INTO repo_resolver(pattern, project_slug) VALUES (?,?)",
                (pattern, slug),
            )
            n += 1
    return n


def _seed_exclude(conn: sqlite3.Connection, cfg: dict) -> int:
    patterns = (cfg.get("repo_exclude", {}) or {}).get("repos", []) or []
    n = 0
    for pattern in patterns:
        conn.execute("INSERT OR REPLACE INTO repo_exclude(pattern) VALUES (?)", (pattern,))
        n += 1
    return n


def _seed_machines(conn: sqlite3.Connection, cfg: dict) -> int:
    n = 0
    for mach in cfg.get("machines", []) or []:
        conn.execute(
            "INSERT INTO machines(name, ssh_target, src_root, os) VALUES (?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET ssh_target=excluded.ssh_target, "
            "src_root=excluded.src_root, os=excluded.os",
            (mach["name"], mach.get("ssh_target"), mach.get("src_root"), mach.get("os")),
        )
        n += 1
    return n


def _seed_config(conn: sqlite3.Connection, cfg: dict) -> int:
    hours = cfg.get("hours", {}) or {}
    dedup = cfg.get("dedup", {}) or {}
    n = 0
    conn.execute(
        "INSERT OR REPLACE INTO config(key, value) VALUES ('local_tz', ?)",
        (configmod.local_tz(cfg),),
    )
    n += 1
    # Loomwork shared-root collision guard (Section 4.2); may be a string or a list.
    shared = dedup.get("shared_root_collision")
    if shared:
        if isinstance(shared, (list, tuple)):
            shared = ",".join(str(s) for s in shared)
        conn.execute(
            "INSERT OR REPLACE INTO config(key, value) VALUES ('shared_root_collision', ?)",
            (str(shared),))
        n += 1
    for month, factor in (hours.get("factors", {}) or {}).items():
        conn.execute(
            "INSERT OR REPLACE INTO config(key, value) VALUES (?,?)",
            (f"hours_factor.{month}", str(factor)),
        )
        n += 1
    return n
