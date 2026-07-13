"""Backfill deep_dive_seeds from the site's ALREADY-published deep dives.

For each project mapped in [site_content] that has a harvested published dive, extract its origin
section (the first H2, prose VERBATIM) and infer its visibility from the dive's own Current Status
framing, then write a deep_dive_seeds row - so the generator starts from the real origins the site
already tells, instead of asking the operator to retype them. PURE python: no model dispatch, no
api-router (the seed is the one artifact that is never model-written). Idempotent, and never
overwrites a seed newer than the dive it would stamp, so a hand-edited seed survives a re-run.

All the logic lives in worklog/deep_dive.backfill_seeds_from_dives; this module is a thin runnable
entry point (mirrors worklog/init_db.py).

    python3 -m worklog.seed_backfill [--db worklog.db] [--toml worklog.toml]
"""

from __future__ import annotations

import argparse

from . import config as configmod
from . import db as dbmod
from . import deep_dive


def _summary_line(label: str, slugs: list) -> str:
    """One ASCII summary line: 'label: N' plus the slugs in parens when there are any."""
    line = f"{label}: {len(slugs)}"
    if slugs:
        line += " (" + ", ".join(str(s) for s in slugs) + ")"
    return line


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Backfill deep_dive_seeds from the site's published deep dives."
    )
    ap.add_argument("--db", default="worklog.db", help="path to the worklog SQLite db")
    ap.add_argument("--toml", default=None, help="path to worklog.toml (default: repo copy)")
    args = ap.parse_args(argv)

    cfg = configmod.load(args.toml) if args.toml else configmod.load()
    conn = dbmod.connect(args.db)
    summary = deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    conn.commit()

    print(f"db: {args.db}")
    print(_summary_line("seeded", summary["seeded"]))
    print(_summary_line("skipped (seed newer than dive)", summary["skipped_newer"]))
    print(_summary_line("no extractable origin", summary["no_origin"]))
    print(_summary_line("mapped but no published dive", summary["no_dive"]))
    print(_summary_line("visibility left unset", summary["visibility_unset"]))
    if summary["errors"]:
        print(_summary_line("errors (degraded)", summary["errors"]))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
