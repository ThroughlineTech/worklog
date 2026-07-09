"""Read hub-only secret config from /etc/worklog/.env.

This intentionally does not read .build/config.toml or any Plane/GitHub helper config.
The hub owns the real .env file; tests pass a temporary path.
"""

from __future__ import annotations

from pathlib import Path

DEFAULT_ENV = Path("/etc/worklog/.env")


def load_env(path: str | Path = DEFAULT_ENV) -> dict[str, str]:
    """Parse KEY=VALUE lines from a dotenv-style file without mutating os.environ."""
    env: dict[str, str] = {}
    p = Path(path)
    with p.open("r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = _strip_inline_comment(value.strip())
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            if key:
                env[key] = value
    return env


def require(env: dict[str, str], *keys: str) -> dict[str, str]:
    """Return selected keys or raise a clear RuntimeError listing anything missing."""
    missing = [k for k in keys if not env.get(k)]
    if missing:
        raise RuntimeError(f"missing required secret(s) in .env: {', '.join(missing)}")
    return {k: env[k] for k in keys}


def _strip_inline_comment(value: str) -> str:
    """Drop unquoted inline comments: FOO=bar # comment -> bar."""
    if not value or value[0] in {"'", '"'}:
        return value
    marker = value.find(" #")
    return value[:marker].rstrip() if marker >= 0 else value
