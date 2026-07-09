"""Alias so `python -m worklog <verb> ...` works the same as `python -m worklog.cli <verb> ...`.

The primary/documented invocation is `python -m worklog.cli` (see worklog/cli.py's module
docstring for why); this file is a thin convenience delegation, not a second implementation.
"""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
