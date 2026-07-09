"""Timestamp normalization: every commit time is stored as UTC AND as a configured
local tz (America/Los_Angeles) so day buckets (authored_date_local) are meaningful.

Input is whatever git emits: strict-ISO author date (git '%aI', carries the offset) or a
unix epoch (git '%at'). Requires the IANA tz database (Linux has it; the pinned `tzdata`
package supplies it on Windows) - see requirements.txt.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

DEFAULT_TZ = "America/Los_Angeles"


def parse_git_time(value: str | int | float) -> datetime:
    """Parse a git author time into an aware datetime.

    Accepts an epoch (int/float or a bare numeric string) or a strict-ISO string with an
    offset (e.g. '2026-02-15T19:30:00-08:00'). A naive ISO string is assumed to be UTC.
    """
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    s = str(value).strip()
    if s.isdigit() or (s and s[0] in "+-" and s[1:].isdigit()):
        return datetime.fromtimestamp(int(s), tz=timezone.utc)
    # Tolerate a trailing 'Z'.
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def normalize(value: str | int | float, tz_name: str = DEFAULT_TZ) -> tuple[str, str, str]:
    """Return (authored_utc, authored_local, authored_date_local).

    - authored_utc:        ISO-8601 in UTC
    - authored_local:      ISO-8601 in tz_name
    - authored_date_local: YYYY-MM-DD in tz_name (the day bucket)
    """
    dt = parse_git_time(value)
    utc = dt.astimezone(timezone.utc)
    local = dt.astimezone(ZoneInfo(tz_name))
    return utc.isoformat(), local.isoformat(), local.date().isoformat()
