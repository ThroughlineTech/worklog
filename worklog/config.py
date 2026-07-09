"""Load the non-secret worklog.toml (Section 6) with tomllib (stdlib, py3.11+).

Secrets are NOT read here - they live only in /etc/worklog/.env on the hub. This module
only parses the reviewable, versioned config: machines, github accounts, author identity,
dedup rules, repo->project map, exclusions, and the hours-model factors.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

# Repo-root worklog.toml is the versioned copy; the hub deploys it to /etc/worklog/.
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOML = REPO_ROOT / "worklog.toml"


def load(path: str | Path = DEFAULT_TOML) -> dict:
    """Parse worklog.toml into a plain dict."""
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def local_tz(cfg: dict) -> str:
    """Configured local timezone; defaults to America/Los_Angeles (Section 6)."""
    return (cfg.get("hours", {}) or {}).get("local_tz") or "America/Los_Angeles"
