"""Load the local non-secret worklog.toml (Section 6) with tomllib (stdlib, py3.11+).

Secrets are NOT read here - they live only in /etc/worklog/.env on the hub. This module
only parses the per-install config copied from the versioned worklog.toml.example template:
machines, github accounts, author identity, dedup rules, repo->project map, exclusions, and
the hours-model factors.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

# Copy the versioned worklog.toml.example to this local, git-ignored runtime path.
# The hub deploys the local file to /etc/worklog/worklog.toml.
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOML = REPO_ROOT / "worklog.toml"
HUB_TOML = Path("/etc/worklog/worklog.toml")


def _resolve_path(path: str | Path | None) -> Path:
    if path is not None:
        return Path(path)
    if configured := os.environ.get("WORKLOG_CONFIG"):
        return Path(configured)
    if DEFAULT_TOML.is_file():
        return DEFAULT_TOML
    if HUB_TOML.is_file():
        return HUB_TOML
    raise FileNotFoundError(
        f"{DEFAULT_TOML} not found; copy worklog.toml.example to worklog.toml "
        "and adapt it for this installation"
    )


def load(path: str | Path | None = None) -> dict:
    """Parse the local worklog.toml into a plain dict."""
    with _resolve_path(path).open("rb") as fh:
        return tomllib.load(fh)


def local_tz(cfg: dict) -> str:
    """Configured local timezone; defaults to America/Los_Angeles (Section 6)."""
    return (cfg.get("hours", {}) or {}).get("local_tz") or "America/Los_Angeles"
