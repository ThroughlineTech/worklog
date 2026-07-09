"""Optional prose narration via the Anthropic-shaped api-router (Phase 5 / ticket 25, 5.2).

docs/WORKFLOW.md Section 7: `narrate(result) -> optional prose summary via api-router (behind
--narrate / a UI toggle; off by default)`. The default answer path stays data-first (exact SQL
output); narration is a thin, opt-in prose layer over a query-core result.

Design (kept stdlib-first, matching the harvesters rather than adding the `anthropic` SDK):
- The api-router is a self-hosted, *Anthropic-shaped* endpoint whose URL lives in the hub-only
  /etc/worklog/.env as `APIROUTER_URL` (Section 6). We POST a minimal Anthropic Messages-API
  request (model + max_tokens + system + one user message) with urllib - the same transport the
  four harvesters use - and read the text out of the `content` blocks. No `temperature`/`top_p`
  (removed on current Claude models; a minimal body is the most compatible), no streaming.
- Secrets stay in .env: `APIROUTER_URL` (required for narration) and optional `APIROUTER_MODEL`
  (which model the router should route to; the router's catalog is a deployment concern, so it is
  configured alongside the URL rather than hardcoded). Absent URL -> narration is simply off.
- Graceful degradation is the invariant (ticket AC): a missing/unreachable/malformed api-router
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

from . import secrets as secretsmod

_log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-4-8"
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


def _default_fetch(url: str, body: dict, timeout: float) -> dict:
    """POST an Anthropic-shaped Messages request to the api-router; return the parsed JSON.

    Isolated so tests inject a fake `fetch` and never touch the network. Mirrors the harvesters'
    urllib usage (explicit User-Agent, JSON in/out).
    """
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
    )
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
    model: str | None = None,
    env_path=None,
    fetch=None,
    timeout: float = DEFAULT_TIMEOUT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> str | None:
    """Return a prose summary of a query-core `result`, or None if narration is unavailable.

    `apirouter_url`/`model` default to `APIROUTER_URL`/`APIROUTER_MODEL` from the hub .env (or the
    `env_path` a test points at). `fetch` is injectable for testing. Never raises: any failure to
    reach or parse the api-router returns None (data-first degradation, the ticket's AC).
    """
    url = apirouter_url
    resolved_model = model
    if url is None or resolved_model is None:
        try:
            env = secretsmod.load_env(env_path) if env_path is not None else secretsmod.load_env()
        except OSError:
            env = {}
        if url is None:
            url = env.get("APIROUTER_URL")
        if resolved_model is None:
            resolved_model = env.get("APIROUTER_MODEL") or DEFAULT_MODEL

    if not url:
        # No api-router configured -> narration is simply off (not an error).
        return None

    body = {
        "model": resolved_model,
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

    fetch = fetch or _default_fetch
    try:
        payload = fetch(url, body, timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        _log.warning("narrate: api-router call failed (%s): %s", url, e)
        return None

    text = _extract_text(payload)
    if text is None:
        _log.warning("narrate: api-router returned no text content")
    return text
