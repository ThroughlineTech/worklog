"""Auth core (ticket 27, Phase 4.4): password hashing + server-side sessions.

worklog/web.py's AuthMiddleware and the /api/login, /api/logout, /api/admin/password routes
are the only callers of this module - everything here is pure db-in/db-out logic with no
FastAPI/Starlette imports, so it is trivially unit-testable and reusable if a CLI "change
admin password" command is ever wanted (not built now - out of this ticket's scope).

Judgment calls (see the ticket report for the full writeup; summarized here for future
readers of this module):

- **Hashing**: stdlib-only `hashlib.pbkdf2_hmac("sha256", ...)` (AGENTS.md's stdlib-first
  rule; the ticket explicitly forbids bcrypt/passlib/argon2 as new deps). A random per-hash
  salt (`secrets.token_bytes`, NOT a single per-install salt - each password change gets a
  fresh salt) plus the iteration count are stored alongside the hash in one self-describing
  string: 'pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>'. This means the KDF cost can be
  bumped later (a new iteration count) without a schema migration or invalidating the ability
  to verify old hashes - verify_password() reads the iteration count from the stored string,
  not from a constant. ITERATIONS=200_000 is a deliberate middle ground: high enough to
  meaningfully slow an offline brute force of a stolen db (this is a single-operator internal
  tool, not a multi-tenant SaaS, so the threat model does not call for OWASP's current
  600k-iteration recommendation, which would add ~1s of latency to every login and to this
  test suite for no proportionate benefit here), low enough that login and the test suite
  (which logs in for real, not via a bypass - see tests/test_web.py) stay responsive
  (~150-300ms/hash on typical hardware).
- **Sessions**: DB-backed (see 0004_auth.sql), not a signed cookie - the cookie carries only
  the opaque `secrets.token_urlsafe(32)` token. SESSION_TTL=14 days: long enough that a
  single operator does not have to re-log-in every session, short enough that a leaked/stale
  cookie does not stay valid indefinitely (this is not a "remember me forever" consumer app).
  Expired sessions are cleaned up lazily (deleted the moment `validate_session` notices the
  expiry) rather than via a background sweeper - a scheduled cleanup job is not worth the
  extra moving part for a single-operator tool with at most a handful of session rows ever.
- **Login rate limiting**: the single admin credential is published to the internet via a
  Cloudflare Tunnel and its default value (`w0rkl0gpassw0rd`) is documented in the ticket itself, so
  PBKDF2's ~150-300ms/hash cost alone is not a sufficient brute-force deterrent for the window
  between "tunnel goes live" and "operator changes the password". `is_login_locked_out` /
  `record_login_failure` / `clear_login_failures` track failed `/api/login` attempts **per
  caller IP**, in-process memory (a plain dict guarded by a lock), NOT DB-backed - deliberately
  ephemeral, same cost/benefit judgment as session cleanup above: losing the counters on a
  process restart just gifts an attacker a few more free guesses, which does not justify a
  migration/table for what is fundamentally short-window bookkeeping. `LOGIN_ATTEMPT_LIMIT=5`
  failures within `LOGIN_ATTEMPT_WINDOW=15 minutes` locks that IP out (HTTP 429) until the
  window ages out; a successful login clears that IP's counter immediately. Per-IP (not
  global) so one locked-out attacker cannot deny the real operator's own login. This relies on
  `request.client.host` actually reflecting the real client IP rather than cloudflared's
  loopback connection - true here because the hub's uvicorn keeps `proxy_headers`'s default-on
  behavior with `forwarded_allow_ips` matching the tunnel's loopback peer (see worklog/web.py's
  cookie-`Secure`-flag judgment call, which relies on the exact same default-config fact).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

DEFAULT_PASSWORD = "w0rkl0gpassw0rd"

_ALGO = "pbkdf2_sha256"
ITERATIONS = 200_000
_SALT_BYTES = 16

SESSION_COOKIE_NAME = "worklog_session"
SESSION_TTL = timedelta(days=14)
_TOKEN_BYTES = 32

LOGIN_ATTEMPT_LIMIT = 5
LOGIN_ATTEMPT_WINDOW = timedelta(minutes=15)
_login_failures: dict[str, list[datetime]] = {}
_login_failures_lock = threading.Lock()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


# --------------------------------------------------------------------------- password hashing


def hash_password(password: str, *, iterations: int = ITERATIONS) -> str:
    """Hash `password` with a fresh random salt. Returns a self-describing string:
    'pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>' - storing the algorithm/iterations/salt
    alongside the hash means the KDF cost can change over time without breaking verification
    of previously-stored hashes (verify_password reads iterations/salt from the string itself)."""
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_ALGO}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time compare `password` against a `hash_password()`-produced string. Returns
    False (never raises) for a malformed/unrecognized stored value so a corrupt row fails
    closed rather than 500ing the login route."""
    try:
        algo, iterations_s, salt_hex, hash_hex = stored.split("$")
        if algo != _ALGO:
            return False
        iterations = int(iterations_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, AttributeError):
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(candidate, expected)


# --------------------------------------------------------------------------- admin credential


def ensure_default_admin(conn: sqlite3.Connection) -> None:
    """Idempotently seed the single admin_credential row with the hashed default password on
    first run (acceptance criterion: "default 'w0rkl0gpassw0rd' seeded on first run" / "a fresh
    worklog.db is immediately usable with the documented default"). A cheap single-row lookup;
    safe to call on every request (worklog/web.py's AuthMiddleware does) since it is a no-op
    after the first successful insert."""
    row = conn.execute("SELECT 1 FROM admin_credential WHERE id = 1").fetchone()
    if row is not None:
        return
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO admin_credential(id, password_hash, updated_utc) "
            "VALUES (1, ?, ?)",
            (hash_password(DEFAULT_PASSWORD), _utc_now_iso()),
        )


def get_password_hash(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT password_hash FROM admin_credential WHERE id = 1").fetchone()
    return row[0] if row else None


def set_password_hash(conn: sqlite3.Connection, password_hash: str) -> None:
    with conn:
        conn.execute(
            "UPDATE admin_credential SET password_hash = ?, updated_utc = ? WHERE id = 1",
            (password_hash, _utc_now_iso()),
        )


# --------------------------------------------------------------------------------- sessions


def create_session(conn: sqlite3.Connection, *, ttl: timedelta = SESSION_TTL) -> str:
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    now = _utc_now()
    expires = now + ttl
    with conn:
        conn.execute(
            "INSERT INTO sessions(token, created_utc, expires_utc) VALUES (?,?,?)",
            (token, now.isoformat(), expires.isoformat()),
        )
    return token


def validate_session(conn: sqlite3.Connection, token: str | None) -> bool:
    """True iff `token` names a session row that has not expired. Lazily deletes the row if it
    HAS expired (see module docstring: no background sweeper for this low-volume table)."""
    if not token:
        return False
    row = conn.execute("SELECT expires_utc FROM sessions WHERE token = ?", (token,)).fetchone()
    if row is None:
        return False
    try:
        expires = datetime.fromisoformat(row[0])
    except ValueError:
        return False
    if expires <= _utc_now():
        with conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        return False
    return True


def delete_session(conn: sqlite3.Connection, token: str | None) -> None:
    """Log out: delete one session row. A no-op (not an error) if `token` is None/unknown -
    logging out twice, or with a stale/expired cookie, should never 500."""
    if not token:
        return
    with conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def delete_other_sessions(conn: sqlite3.Connection, *, keep_token: str | None) -> None:
    """Invalidate every session except `keep_token`. Called on password change (acceptance
    criterion: "re-auth on change") to scope "re-auth" as "every OTHER session stops trusting
    the old password" - the session doing the changing keeps working (see auth.py's module
    docstring / the ticket report: this deliberately avoids a design where changing the
    password could accidentally lock the operator out of the tab they just used to change it).
    `keep_token=None` invalidates every session with no exception."""
    with conn:
        if keep_token:
            conn.execute("DELETE FROM sessions WHERE token != ?", (keep_token,))
        else:
            conn.execute("DELETE FROM sessions")


# ------------------------------------------------------------------------- login rate limiting


def _prune(attempts: list[datetime], now: datetime) -> list[datetime]:
    cutoff = now - LOGIN_ATTEMPT_WINDOW
    return [t for t in attempts if t > cutoff]


def is_login_locked_out(client_key: str) -> bool:
    """True iff `client_key` (the caller's IP) has LOGIN_ATTEMPT_LIMIT or more failed login
    attempts within the last LOGIN_ATTEMPT_WINDOW. See module docstring's "Login rate limiting"
    bullet for why this is in-memory/per-IP rather than DB-backed/global."""
    now = _utc_now()
    with _login_failures_lock:
        attempts = _prune(_login_failures.get(client_key, []), now)
        if attempts:
            _login_failures[client_key] = attempts
        else:
            _login_failures.pop(client_key, None)
        return len(attempts) >= LOGIN_ATTEMPT_LIMIT


def record_login_failure(client_key: str) -> None:
    """Record one failed login attempt for `client_key` (called on a wrong-password /api/login
    only - never on a successful one, see clear_login_failures)."""
    now = _utc_now()
    with _login_failures_lock:
        attempts = _prune(_login_failures.get(client_key, []), now)
        attempts.append(now)
        _login_failures[client_key] = attempts


def clear_login_failures(client_key: str) -> None:
    """Reset `client_key`'s failed-attempt counter - called on a successful login so a correct
    password immediately lifts any partial lockout for that IP."""
    with _login_failures_lock:
        _login_failures.pop(client_key, None)


def reset_login_attempts() -> None:
    """Test-only hook: wipe ALL tracked failed-login state, every key at once. No production
    caller uses this (real code only ever touches its own client_key via the three functions
    above) - it exists solely so tests/test_web.py's shared TestClient identity (every
    TestClient reports the same request.client host) does not leak failed-attempt counts across
    otherwise-unrelated test cases; see that file's `_client()` helper."""
    with _login_failures_lock:
        _login_failures.clear()
