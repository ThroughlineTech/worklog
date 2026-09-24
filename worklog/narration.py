"""Optional prose narration via the Anthropic-shaped api-router (Phase 5 / ticket 25, 5.2).

docs/WORKFLOW.md Section 7: `narrate(result) -> optional prose summary via api-router (behind
--narrate / a UI toggle; off by default)`. The default answer path stays data-first (exact SQL
output); narration is a thin, opt-in prose layer over a query-core result.

Design (kept stdlib-first, matching the harvesters rather than adding the `anthropic` SDK):
- The api-router (claude-dash) is a capability-first gateway: `POST /v1/chat`, auth header
  `x-api-key: dash_...`, and a body that is Anthropic Messages shape PLUS a `tier`
  (quick|balanced|smart) instead of a raw `model`. Its response is genuine Anthropic-shaped
  (`content: [{type:"text", text}]`), so parsing is the standard content-block join. We POST it
  with urllib - the same transport the four harvesters use. `anthropic-version` is a hard 400 on
  this router, so it is never sent (we do not send it anyway).
- Connection settings live in the hub-only /etc/worklog/.env (Section 6): `APIROUTER_URL` (the full
  `.../v1/chat` endpoint - required for narration), `APIROUTER_KEY` (the `dash_...` key, sent as
  the `x-api-key` header, header-only and never logged). The narration tier is captured from
  `ai.narration_tier` in worklog.toml at startup (default `quick`, enough for a 2-4 sentence
  summary). Absent URL -> narration off.
- Graceful degradation is the invariant (ticket AC): a missing/unreachable/malformed/401 router
  returns None, never raises, so a caller that always calls narrate() when its flag is set falls
  back to data-only output instead of erroring.

This module holds the network + request-shaping code; `worklog.query.narrate()` is the Section 7
entry point that delegates here so the query core keeps one public narration surface.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

from . import config
from . import secrets as secretsmod

_log = logging.getLogger(__name__)

DEFAULT_MAX_TOKENS = 1024
DEFAULT_TIMEOUT = 20.0
# Cap the serialized result fed to the model so a large timeline/hours dump can't blow up the
# request; the summary only needs the shape + headline numbers, not every row.
_MAX_RESULT_CHARS = 12000
_USER_AGENT = "worklog-narrate/1.0"

_SYSTEM = (
    "You summarize a software developer's worklog query result in plain English for the "
    "developer themselves. Write 2 to 4 short sentences. Be concrete: name the actual projects, "
    "counts, and hours that appear in the data. Do not invent numbers or facts that are not in "
    "the data. No preamble and no markdown headers - return only the summary prose."
)


def _default_fetch(url: str, body: dict, headers: dict, timeout: float) -> dict:
    """POST a /v1/chat request to the api-router; return the parsed JSON.

    Isolated so tests inject a fake `fetch` and never touch the network. Mirrors the harvesters'
    urllib usage (explicit headers, JSON in/out). `headers` carries the x-api-key auth.
    """
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (trusted hub URL)
        return json.loads(resp.read().decode("utf-8"))


def _extract_text(payload) -> str | None:
    """Pull the joined text out of an Anthropic Messages response.

    Shape: {"content": [{"type": "text", "text": "..."}, ...], ...}. Any other/empty shape (an
    error envelope, a router that answered with no text block) yields None so the caller degrades
    to data-only.
    """
    if not isinstance(payload, dict):
        return None
    content = payload.get("content")
    if not isinstance(content, list):
        return None
    parts = [
        b.get("text", "")
        for b in content
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    text = "".join(parts).strip()
    return text or None


def narrate(
    result,
    *,
    apirouter_url: str | None = None,
    apirouter_key: str | None = None,
    tier: str | None = None,
    env_path=None,
    fetch=None,
    timeout: float = DEFAULT_TIMEOUT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> str | None:
    """Return a prose summary of a query-core `result`, or None if narration is unavailable.

    `apirouter_url`/`apirouter_key` default to `APIROUTER_URL`/`APIROUTER_KEY` from the hub
    .env (or the `env_path` a test points at). `tier` overrides the narration tier captured
    from worklog.toml at startup. `fetch` is injectable for testing. Any failure to reach
    or parse the api-router returns None (data-first degradation, the ticket's AC).
    """
    url = apirouter_url
    key = apirouter_key
    if url is None or key is None:
        try:
            env = secretsmod.load_env(env_path) if env_path is not None else secretsmod.load_env()
        except (OSError, ValueError):
            # OSError = missing/unreadable .env; ValueError = e.g. a non-UTF-8 file
            # (UnicodeDecodeError). Either way narration is simply off, never a raise (AC).
            env = {}
        if url is None:
            url = env.get("APIROUTER_URL")
        if key is None:
            key = env.get("APIROUTER_KEY")

    if not url:
        # No api-router configured -> narration is simply off (not an error).
        return None

    resolved_tier = tier if tier is not None else config.ai_settings().narration_tier
    body = {
        "tier": resolved_tier,
        "max_tokens": max_tokens,
        "system": _SYSTEM,
        "messages": [
            {
                "role": "user",
                "content": "Summarize this worklog query result:\n\n"
                + json.dumps(result, default=str)[:_MAX_RESULT_CHARS],
            }
        ],
    }
    # Auth via x-api-key (header-only, never logged). No anthropic-version (a hard 400 here).
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    if key:
        headers["x-api-key"] = key

    fetch = fetch or _default_fetch
    try:
        payload = fetch(url, body, headers, timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        # Log the URL + error only - never the headers (they carry the dash_ key).
        _log.warning("narrate: api-router call failed (%s): %s", url, e)
        return None

    text = _extract_text(payload)
    if text is None:
        _log.warning("narrate: api-router returned no text content")
    return text
