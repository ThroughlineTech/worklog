"""Repo -> project_slug resolver and fork/vendored exclusion matching (Section 4.3).

Seed data lives in worklog.toml; DO NOT re-derive it. Patterns are fnmatch globs matched
(case-insensitively) against a repo's canonical name and its src-relative path, so both
repo-name entries ("rejog-ios") and path entries ("Tools/*", "sqzarr/pdarr") resolve.
"""

from __future__ import annotations

from fnmatch import fnmatchcase


def _candidates(canonical_name: str | None, rel_path: str | None) -> list[str]:
    out: list[str] = []
    if canonical_name:
        out.append(canonical_name.strip().lower())
    if rel_path:
        rel = rel_path.strip().replace("\\", "/").lower()
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        if rel:
            # every path suffix, so a pattern like 'smoketests/*' matches a nested
            # '_project-lattice/smoketests/minimum-op', not only a top-level 'smoketests/foo'.
            parts = rel.split("/")
            for i in range(len(parts)):
                out.append("/".join(parts[i:]))
    # de-dupe, preserve order
    seen: set[str] = set()
    uniq: list[str] = []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def _matches(pattern: str, candidates: list[str]) -> bool:
    pat = pattern.strip().lower()
    return any(fnmatchcase(c, pat) for c in candidates)


def is_excluded(
    canonical_name: str | None,
    rel_path: str | None,
    exclude_patterns: list[str],
) -> bool:
    """True if the repo matches any exclusion glob (forks/vendored/trivial)."""
    cands = _candidates(canonical_name, rel_path)
    return any(_matches(p, cands) for p in exclude_patterns)


def _specificity(pattern: str) -> tuple[int, int]:
    # Exact (no glob metachar) beats globbed; longer pattern beats shorter.
    is_exact = 0 if any(ch in pattern for ch in "*?[") else 1
    return (is_exact, len(pattern))


def resolve_project(
    canonical_name: str | None,
    rel_path: str | None,
    resolver: list[tuple[str, str]],
) -> str | None:
    """Return the project_slug for a repo, or None if unmapped.

    resolver is [(pattern, project_slug), ...]. When several patterns match, the most
    specific wins (exact over glob, then longest pattern) so 'rejog-ios' beats a broad glob.
    """
    cands = _candidates(canonical_name, rel_path)
    best: tuple[tuple[int, int], str] | None = None
    for pattern, slug in resolver:
        if _matches(pattern, cands):
            score = _specificity(pattern)
            if best is None or score > best[0]:
                best = (score, slug)
    return best[1] if best else None
