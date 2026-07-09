"""Worklog (Throughline Worklog) - self-hosted git/Plane/GitHub timeline harvester.

Phase 1 delivers the store schema, the two git harvesters (mirror + SSH), the
union-by-SHA dedup / repo-identity core, and the Section 8 acceptance-oracle gate.
Phase 2 adds Plane and GitHub metadata harvesters.
See docs/WORKFLOW.md - that spec is the source of truth.
"""

__all__ = [
    "db", "config", "timeutil", "resolve", "seed", "identity",
    "harvest_plane", "harvest_github", "secrets",
]
