-- 0006_report_cache.sql - Phase 6 follow-up (ticket 45): cache of report-agent map/reduce
-- LLM responses, so repeated report runs over an unchanged corpus skip redundant api-router
-- calls (the expensive part of report generation: one smart-tier dispatch per project plus
-- one reduce dispatch, tens of seconds each).
--
-- cache_key is sha256 over (system prompt + "\x00" + user content) - the ENTIRE model input.
-- The MAP user content embeds the budget-bounded corpus + the project header (deterministic
-- figures included), and the REDUCE content embeds the figures + all map prose, so any corpus,
-- window, selection, budget, or prompt-text change flips the key. That content-hash IS the
-- invalidation mechanism: no separate high-water bookkeeping to drift out of sync with what
-- the model actually saw. kind is "map" or "reduce" (diagnostic only). Rows are pruned in code
-- (worklog/report_agent.py _cache_put) to the newest ~500 by created_utc - no SQL triggers.
--
-- Idempotency: CREATE TABLE IF NOT EXISTS like 0001-0005; the migration runner
-- (worklog/db.py apply_migrations) records this version in schema_migrations so a re-run is a
-- no-op regardless. ASCII only.

CREATE TABLE IF NOT EXISTS report_cache (
  cache_key   TEXT PRIMARY KEY,
  kind        TEXT,
  created_utc TEXT,
  response    TEXT
);
