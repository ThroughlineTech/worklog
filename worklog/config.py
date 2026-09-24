"""Load the local non-secret worklog.toml (Section 6) with tomllib (stdlib, py3.11+).

Secrets are NOT read here - they live only in /etc/worklog/.env on the hub. This module
only parses the per-install config copied from the versioned worklog.toml.example template:
machines, github accounts, author identity, dedup rules, repo->project map, exclusions,
hours-model factors, and AI routing tiers.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

# Copy the versioned worklog.toml.example to this local, git-ignored runtime path.
# The hub deploys the local file to /etc/worklog/worklog.toml.
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOML = REPO_ROOT / "worklog.toml"
HUB_TOML = Path("/etc/worklog/worklog.toml")


@dataclass(frozen=True)
class AISettings:
    """Validated AI routing settings captured at application startup."""

    generation_tier: str = "balanced"
    narration_tier: str = "quick"

    def __post_init__(self):
        for name in ("generation_tier", "narration_tier"):
            value = getattr(self, name)
            if not isinstance(value, str) or value not in ("quick", "balanced", "smart"):
                raise ValueError(f"ai.{name} must be one of: quick, balanced, smart")


_ai_settings: AISettings | None = None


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


def configure_ai(path: str | Path | None = None) -> AISettings:
    """Load and validate [ai] once at startup, then publish an immutable snapshot.

    Older configuration files without [ai] retain the balanced generation / quick
    narration defaults. Failed reads or validation leave the previous snapshot intact.
    """
    section = load(path).get("ai", {})
    if not isinstance(section, dict):
        raise ValueError("ai must be a TOML table with generation_tier and narration_tier")
    settings = AISettings(
        generation_tier=section.get("generation_tier", "balanced"),
        narration_tier=section.get("narration_tier", "quick"),
    )
    global _ai_settings
    _ai_settings = settings
    return settings


def ai_settings() -> AISettings:
    """Return the startup snapshot without rereading the configuration on each request.

    Direct library callers may initialize lazily; without a config file they use the
    same defaults. Application startup calls configure_ai() explicitly, so a missing or
    invalid installation config is reported before the application serves requests.
    """
    global _ai_settings
    if _ai_settings is None:
        try:
            configure_ai()
        except FileNotFoundError:
            _ai_settings = AISettings()
    return _ai_settings


def local_tz(cfg: dict) -> str:
    """Configured local timezone; defaults to America/Los_Angeles (Section 6)."""
    return (cfg.get("hours", {}) or {}).get("local_tz") or "America/Los_Angeles"
