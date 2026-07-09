-- 0004_auth.sql - web auth (ticket 27, Phase 4.4): single admin credential + server-side
-- sessions for the now internet-facing web UI (Cloudflare Tunnel at
-- worklog.example.com, docs/WORKFLOW.md Section 7 item 6).
--
-- Only two tables are added here. The existing `config` table (0001_initial.sql) already
-- serves a different purpose (v_hours_factor's 'hours_factor.YYYY-MM' keys) - reusing it for
-- auth would conflate two unrelated concerns under one KEY/VALUE shape, so auth gets its own
-- tables instead, per this ticket's explicit instruction.
--
-- Seeding the default password ('w0rkl0gpassw0rd') is NOT done here in SQL: a per-install random
-- salt (secrets.token_bytes) cannot be generated inside a static .sql script, so
-- worklog/auth.py's ensure_default_admin() does it in Python, idempotently, the first time
-- any request needs the admin_credential row (see that module's docstring). This migration
-- only creates the (empty) tables.

-- Single-row table: exactly one admin account. `id INTEGER PRIMARY KEY CHECK (id = 1)` enforces
-- "exactly one row" at the schema level - a second INSERT would collide on the PK/CHECK.
CREATE TABLE IF NOT EXISTS admin_credential (
  id            INTEGER PRIMARY KEY CHECK (id = 1),
  password_hash TEXT NOT NULL,   -- self-describing: 'pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>'
  updated_utc   TEXT NOT NULL
);

-- Server-side sessions: the opaque token (secrets.token_urlsafe) is the ONLY thing the cookie
-- carries; this table is the source of truth so sessions survive uvicorn restarts (SQLite is
-- already this app's single source of persistent state - see worklog/db.py's connect()
-- docstring for the same philosophy re: per-request connections).
CREATE TABLE IF NOT EXISTS sessions (
  token       TEXT PRIMARY KEY,
  created_utc TEXT NOT NULL,
  expires_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sessions_expires ON sessions(expires_utc);
