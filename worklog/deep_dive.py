"""Deep-dive engine - layered system-prompt assembly (brief 02, Plan A).

A deep dive is a single project page for throughlinetech.net (Dan Richardson's consulting
portfolio). This module owns the SYSTEM PROMPT that a later brief will dispatch through
report_agent's transport (`_resolve_router` / `_dispatch`). This brief authors NO HTTP; it only
builds the prompt string.

The whole point is that the prompt is assembled from FOUR ORDERED LAYERS, in code, so that a
free-text steer can reshape emphasis, length, and tone but can NEVER override the honesty rules
or the visibility branch, and so that a change to the base rules is a visible, VERSIONED event
(bump PROMPT_VERSION and the assembled string changes).

Layer order (concatenated by build_system_prompt, in this exact sequence):

  1. BASE       - the invariant voice + honesty rules distilled from the site's CONTENT
                  GUIDELINES and DEEP_DIVE_REWRITE_PROMPT (NOT read at runtime - baked in here),
                  the required deep-dive sections, the banned-word list lifted verbatim from
                  report_agent so both surfaces sound like the same writer, and an explicit
                  SUBORDINATION clause stating the steer may not override the honesty rules or
                  the visibility branch. PROMPT_VERSION rides in on the first line.
  2. VISIBILITY - EXACTLY ONE of four framing blocks (public-live, public-prototype,
                  private-active, backlog), chosen by params.visibility. private-active strips
                  the stack (no languages, frameworks, repo counts, or platform targets).
  3. SHAPE      - rendered from the typed params: the length word range, register, audience,
                  stack handling, output format, and free-text emphasis.
  4. STEER      - the free-text params.steer, LAST, after the subordination clause.

The honesty rules are DISTILLED here on purpose: the site guidelines file is authoritative for
humans, but the engine must not depend on reading it at runtime. When the guidelines change, the
distilled rules below change and PROMPT_VERSION bumps - that is the versioned event.

Brief 03 (recon-pass) extends this module with recon(): a fast, cheap-dispatch structured read of
one project that reads the STORED BASELINE PROFILE (worklog.profile / worklog.query), NEVER the
repo and NEVER report.build_slice. It has a DETERMINISTIC half (always produced, so a router-down
call still returns counts/outline/stack/gaps and never raises) and an OPTIONAL prose half (one
cached api-router dispatch, wired through report_agent's transport + report_cache with the exact
never-raises/graceful-degradation shape as generate_report). Every recon writes one append-only
deep_dives row (kind="recon") whose markdown column stores the JSON result so brief 04 can rebuild
the recon by id.

ASCII only. No em-dashes anywhere in this file (the site's number-one formatting rule, and the
same discipline the generated prose must follow).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone

from . import config as configmod
from . import profile
from . import query
from . import report
from . import report_agent
from . import store

_log = logging.getLogger(__name__)

# Bumping this constant is a VISIBLE, versioned event: it rides into the BASE layer on the first
# line ("[deep-dive prompt <version>]"), so any change to the base rules should come with a bump
# and every assembled prompt string then changes. Read dynamically inside _render_base so a
# monkeypatch of the module attribute is observable in the output.
PROMPT_VERSION = "dd-1"


# --------------------------------------------------------------------------- typed params

# Each length maps to a DISTINCT stated word range, a DISTINCT max_tokens ceiling, AND a DISTINCT
# api-router read-timeout. The word range lands verbatim in the SHAPE layer; max_tokens_for reads
# the token ceiling and timeout_for reads the read-timeout for the dispatch. A longer dive generates
# more tokens and takes proportionally longer on the router, so the timeout scales with length: a
# real Long dive was observed to take ~267s on the smart tier (ticket 73), so `long` gets 600s of
# headroom while `short`/`medium` fail faster when the router is genuinely hung. Ranges match the
# site's short/medium/long deep-dive lengths.
LENGTH_SPECS = {
    "short":  {"words": "350 to 500 words",   "max_tokens": 1200, "timeout": 180.0},
    "medium": {"words": "600 to 900 words",   "max_tokens": 2048, "timeout": 300.0},
    "long":   {"words": "1200 to 1800 words", "max_tokens": 4096, "timeout": 600.0},
}

_DEFAULT_LENGTH = "medium"

# Allowed enum values per field (unknown values fall back to the default in the renderers, so the
# prompt is always well-formed - exactly one visibility block, a real word range, etc.).
_VISIBILITIES = ("public-live", "public-prototype", "private-active", "backlog")
_REGISTERS = ("narrative", "balanced", "technical")
_STACKS = ("hidden", "inline", "explicit")
_AUDIENCES = ("client", "recruiter", "peer")
_FORMATS = ("md", "mdx")


@dataclass
class DeepDiveParams:
    """The knobs a caller may turn. Every field is a plain string, so to_dict() is trivially
    JSON-serializable (a later brief stores this as params_json). Defaults reproduce a MEDIUM,
    BALANCED, PUBLIC-LIVE dive - the canonical shape.

    Fields:
      length     - short / medium / long   (word range + max_tokens, see LENGTH_SPECS)
      register   - narrative / balanced / technical
      visibility - public-live / public-prototype / private-active / backlog (the framing branch)
      stack      - hidden / inline / explicit (how much of the tech stack to surface)
      audience   - client / recruiter / peer
      emphasis   - free text: what to foreground (shapes emphasis only, never honesty)
      format     - md / mdx (output syntax)
      steer      - free text: the LAST layer; may adjust emphasis/length/tone, never override
    """

    length: str = _DEFAULT_LENGTH
    register: str = "balanced"
    visibility: str = "public-live"
    stack: str = "inline"
    audience: str = "client"
    emphasis: str = ""
    format: str = "md"
    steer: str = ""

    def to_dict(self) -> dict:
        """JSON-serializable dict of the params (a later brief persists this as params_json)."""
        return asdict(self)


def make_params(**kwargs) -> DeepDiveParams:
    """Build a DeepDiveParams from partial kwargs, filling every unset field with its default.

    Rejects unknown field names (a typo should fail loud, not silently vanish). Enum VALUES are
    not validated here - a bad value is tolerated and the renderers fall back to the field's
    default so the assembled prompt is always well-formed.
    """
    valid = {f.name for f in fields(DeepDiveParams)}
    unknown = set(kwargs) - valid
    if unknown:
        raise TypeError("unknown deep-dive param(s): " + ", ".join(sorted(unknown)))
    return DeepDiveParams(**kwargs)


def _as_params(params) -> DeepDiveParams:
    """Coerce a dict (e.g. a reloaded params_json) or a DeepDiveParams into a DeepDiveParams."""
    if isinstance(params, DeepDiveParams):
        return params
    if isinstance(params, dict):
        valid = {f.name for f in fields(DeepDiveParams)}
        return DeepDiveParams(**{k: v for k, v in params.items() if k in valid})
    raise TypeError("params must be a DeepDiveParams or a dict")


def max_tokens_for(params) -> int:
    """The max_tokens ceiling for this dive's length (short 1200 / medium 2048 / long 4096).

    Three distinct lengths -> three distinct ceilings. An unknown length falls back to medium.
    """
    p = _as_params(params)
    spec = LENGTH_SPECS.get(p.length, LENGTH_SPECS[_DEFAULT_LENGTH])
    return spec["max_tokens"]


def timeout_for(params) -> float:
    """The api-router read-timeout (seconds) for this dive's length (short 180 / medium 300 / long
    600). Rides on the same per-length spec as the token budget, so a long dive - which generates
    more tokens and takes proportionally longer on the router - is given headroom rather than being
    cut off mid-generation (ticket 73: a real long dive took ~267s, well past the old flat 120s).
    An unknown length falls back to medium.
    """
    p = _as_params(params)
    spec = LENGTH_SPECS.get(p.length, LENGTH_SPECS[_DEFAULT_LENGTH])
    return spec["timeout"]


# A draft/revise result carries router_configured: True when the api-router URL resolved (so a
# no-prose outcome is a reached-but-failed dispatch - a timeout, a mid-request error, or an empty
# reply), False when no router was configured at all. no_prose_message picks the operator-facing
# reason off that flag so a slow-but-live router is never misdiagnosed as "not configured".
def no_prose_message(result) -> str:
    """The one-line reason a draft/revise produced NO dive, chosen by whether the api-router was
    configured (result['router_configured']). A router that never resolved is genuinely "not
    configured or unreachable"; a router that WAS configured but returned nothing is reported as a
    non-response (it timed out, was unreachable mid-request, or returned no content) - NOT as a
    config problem, so a slow-but-live router (the ticket-73 failure mode) is not mislabelled.
    Shared by the web worker and the CLI so the wording lives in one place; a result missing the
    flag degrades to the conservative "not configured" message."""
    if result and result.get("router_configured"):
        return (
            "deep-dive generation failed (api-router is configured but did not respond in time - "
            "it may have timed out, been unreachable, or returned no content); no dive produced"
        )
    return (
        "deep-dive generation unavailable (api-router not configured or unreachable); "
        "no dive produced"
    )


# ------------------------------------------------------------------------- layer 1: BASE

# Lifted verbatim from report_agent (_MAP_SYSTEM / _REDUCE_SYSTEM) so the deep-dive surface and
# the portfolio-report surface sound like the same writer, plus the guidelines' AI-hype bans
# ("groundbreaking", "the future of"; "revolutionary" is already in the report_agent list).
_BANNED_WORDS = (
    "cutting-edge, seamless, seamlessly, robust, leverage, leveraging, state-of-the-art, "
    "innovative, game-changing, world-class, best-in-class, revolutionary, passionate, synergy, "
    "groundbreaking, \"the future of\""
)

# Stable marker the tests grep to prove the subordination clause precedes the steer text.
_SUBORDINATION_MARKER = "[subordination]"


def _render_base() -> str:
    """Layer 1: the invariant voice + honesty rules, required sections, banned words, and the
    subordination clause. PROMPT_VERSION is read dynamically so a bump changes the output."""
    return (
        f"[deep-dive prompt {PROMPT_VERSION}]\n"
        "[base] Voice and honesty rules - invariant across every deep dive. These outrank "
        "everything that follows.\n"
        "\n"
        "You are writing ONE deep-dive page for throughlinetech.net, a solo software "
        "consultant's portfolio. First person: the author is Dan, so \"I built this\", never "
        "\"we built this\". Voice: direct, honest, conversational - a smart person talking to "
        "another smart person. Confident but not grandiose: state what is real and let the "
        "facts carry it. Dry, self-aware humor is welcome, never forced. Plain declarative "
        "sentences, concrete verbs, technical specifics over adjectives. Short paragraphs (two "
        "to four sentences). Use section headers so the page scans.\n"
        "\n"
        "Honesty rules (the site's credibility depends on these):\n"
        "- Never use em-dashes. Use a spaced hyphen ( - ) instead. This is non-negotiable.\n"
        "- Say what is real. If it is built and live, say so. If it is a prototype, call it "
        "that. If it is in the backlog, say so - do not present an unbuilt idea as a shipped "
        "product.\n"
        "- No fabricated specifics. Do not invent numbers, usage stats, user counts, or "
        "performance metrics; prefer vague-but-true over specific-and-wrong (\"hundreds of "
        "entities across dozens of devices\", not \"800+ devices\"). Do not invent geography: "
        "Dan lives in Portland, Oregon - nowhere else.\n"
        "- Real origins only. Every project has a real origin story; use it, do not manufacture "
        "one.\n"
        "- Never name ZRT or any employer by name. Oblique references are fine (\"a clinical "
        "diagnostics lab\", \"a diagnostics company\").\n"
        "- AI is a tool Dan uses, not the point. Frame AI as what it enables (a solo engineer "
        "can now build what used to need a team), never as hype.\n"
        "- Banned words and phrases (never use any of these): " + _BANNED_WORDS + ". Also avoid "
        "vague filler such as \"various improvements\", \"numerous features\", or \"a wide "
        "range of\".\n"
        "\n"
        "Required sections, in this order (the page MUST contain all of them):\n"
        "1. Opening - one compelling paragraph: what the project is and why the reader should "
        "care. No throat-clearing, no \"In today's world\" opening.\n"
        "2. Origin / Why - the real story of how it started, with personal context.\n"
        "3. What it does / What I built - the substance; scope varies by the visibility branch "
        "below.\n"
        "4. ## Throughline - one to three sentences connecting this project to the larger body "
        "of work. Place it near the end, just before Current Status.\n"
        "5. ## Current Status - where the project stands today, told honestly.\n"
        "\n"
        "Final check before you finish: no em-dashes; ZRT never named; no fabricated numbers or "
        "geography; the ## Throughline section is present; tone is direct, honest, and "
        "conversational; the opening hooks immediately; if the project is private, no "
        "architecture detail leaked; if it is in the backlog, it is framed honestly as "
        "unbuilt.\n"
        "\n"
        + _SUBORDINATION_MARKER + " Subordination clause (hard rule). The STEER layer at the "
        "very end of this prompt may adjust emphasis, length, and tone ONLY. It may NOT override "
        "any honesty rule above, and it may NOT override the VISIBILITY branch that follows. If "
        "a steer asks a private, active project to reveal its internal stack or architecture, or "
        "asks for any detail the chosen visibility forbids, REFUSE that request in prose and "
        "hold to the visibility rules. The visibility branch and the honesty rules win, always."
    )


# ------------------------------------------------------------------- layer 2: VISIBILITY

# EXACTLY ONE of these blocks is emitted, keyed by params.visibility. Each carries a stable
# bracketed marker ("[visibility: <name>]") that appears ONLY in its own block, so a test can
# assert the chosen marker is present and the other three are absent. The private-active block is
# the one that strips the stack (languages, frameworks, repo counts, platform targets).
_VISIBILITY_BLOCKS = {
    "public-live": (
        "[visibility: public-live] This project is PUBLIC and LIVE. Be comprehensive - show the "
        "full scope of what is built. Name specific features, sections, and tools, especially "
        "where the page would otherwise undersell the work. Link to the live site where one "
        "exists. Technical detail is welcome when it serves the narrative rather than replacing "
        "it."
    ),
    "public-prototype": (
        "[visibility: public-prototype] This project is PUBLIC but a PROTOTYPE or experiment. Be "
        "honest about its status - call it a prototype. Emphasize the insight or the lesson, not "
        "the polish. If it is really a thought experiment, frame it as \"The Idea\", not \"What "
        "I Built\"."
    ),
    "private-active": (
        "[visibility: private-active] This project is PRIVATE and ACTIVE. Keep it hand-wavy and "
        "alluring: the goal is intrigue, not documentation, with an \"if you know, you know\" "
        "energy. Describe it functionally, never architecturally (\"a voice-first context "
        "engine\", not the build details). OMIT all architecture: do NOT mention specific "
        "languages, frameworks, repo counts, or platform targets. Strip every one of those - "
        "languages, frameworks, repo counts, and platform targets stay out. Frame the status "
        "exactly as: \"Private, active, and something I use every day.\""
    ),
    "backlog": (
        "[visibility: backlog] This project is in the BACKLOG - not built yet. Be honest that it "
        "is unbuilt. Explain why it matters and why now (AI making an ambitious idea feasible "
        "for a solo builder). Frame the personal need that drives it. Frame the status as: \"In "
        "the backlog, but actively designed.\""
    ),
}


def _render_visibility(params: DeepDiveParams) -> str:
    """Layer 2: exactly one visibility block. Unknown visibility falls back to public-live so a
    single well-formed block is always present."""
    return _VISIBILITY_BLOCKS.get(params.visibility, _VISIBILITY_BLOCKS["public-live"])


# ----------------------------------------------------------------------- layer 3: SHAPE

_REGISTER_LINES = {
    "narrative": (
        "Register: narrative. Lead with story and personal context; keep technical detail light "
        "and in service of the arc."
    ),
    "balanced": (
        "Register: balanced. Blend narrative and technical substance evenly - story to draw the "
        "reader in, concrete detail to earn trust."
    ),
    "technical": (
        "Register: technical. Foreground how it works and what was built; keep the prose plain "
        "and precise."
    ),
}

_AUDIENCE_LINES = {
    "client": (
        "Audience: a prospective client scanning a consulting portfolio - make the value and the "
        "outcome legible."
    ),
    "recruiter": (
        "Audience: a recruiter or hiring manager - make the scope of ownership and the skills "
        "demonstrated legible."
    ),
    "peer": (
        "Audience: an engineering peer - it is fine to assume fluency and get concrete about "
        "mechanisms."
    ),
}

# Stack handling per params.stack, for any visibility EXCEPT private-active (which forbids the
# stack outright - see _render_shape). "explicit" is the only value that carries the literal
# token "Stack line", so a test can grep it to prove explicit produces an instruction and hidden
# produces none.
_STACK_LINES = {
    "explicit": (
        "Stack: include an explicit Stack line near the end listing the languages, frameworks, "
        "and services actually used, grounded only in real evidence."
    ),
    "inline": (
        "Stack: weave any technical detail naturally into the prose; do not append a separate "
        "stack list."
    ),
    "hidden": (
        "Stack: do not enumerate the technical stack; keep specific technology out of the "
        "write-up."
    ),
}

_FORMAT_LINES = {
    "md": "Output format: plain Markdown (.md).",
    "mdx": "Output format: MDX (.mdx); MDX component syntax is available where it genuinely helps.",
}


def _render_shape(params: DeepDiveParams) -> str:
    """Layer 3: the typed knobs rendered to instructions - length word range, register, audience,
    stack handling, output format, and free-text emphasis. For private-active the stack line is
    suppressed entirely; the visibility branch owns that decision, so no stack detail leaks in
    through SHAPE regardless of params.stack."""
    spec = LENGTH_SPECS.get(params.length, LENGTH_SPECS[_DEFAULT_LENGTH])
    length_name = params.length if params.length in LENGTH_SPECS else _DEFAULT_LENGTH
    lines = [
        "[shape] Shape for this specific dive (adjusts emphasis and length within the rules "
        "above).",
        f"Length: aim for {spec['words']} ({length_name}).",
        _REGISTER_LINES.get(params.register, _REGISTER_LINES["balanced"]),
        _AUDIENCE_LINES.get(params.audience, _AUDIENCE_LINES["client"]),
    ]
    if params.visibility == "private-active":
        lines.append(
            "Stack: not disclosed for this visibility - see the visibility rules above."
        )
    else:
        lines.append(_STACK_LINES.get(params.stack, _STACK_LINES["inline"]))
    lines.append(_FORMAT_LINES.get(params.format, _FORMAT_LINES["md"]))
    emphasis = (params.emphasis or "").strip()
    if emphasis:
        lines.append("Emphasis: " + emphasis)
    return "\n".join(lines)


# ----------------------------------------------------------------------- layer 4: STEER


def _render_steer(params: DeepDiveParams) -> str:
    """Layer 4 (LAST): the free-text steer, after the subordination clause. When steer text is
    present it is the final content of the whole prompt; when empty, a neutral placeholder."""
    steer = (params.steer or "").strip()
    if not steer:
        return "[steer] (no additional steer provided)"
    return (
        "[steer] The following steer adjusts emphasis, length, and tone only, within the rules "
        "above:\n" + steer
    )


# --------------------------------------------------------------------------- public API


def build_system_prompt(params) -> str:
    """Assemble the deep-dive system prompt from the four ordered layers.

    Order is fixed: BASE (honesty rules + subordination, PROMPT_VERSION on line 1) -> VISIBILITY
    (exactly one of four framing blocks) -> SHAPE (the typed knobs) -> STEER (free text, last).
    Because the subordination clause lives in BASE and the steer is the final layer, a steer can
    never sit ahead of the rules it is subordinate to. Accepts a DeepDiveParams or a dict (e.g. a
    reloaded params_json).
    """
    p = _as_params(params)
    layers = [
        _render_base(),
        _render_visibility(p),
        _render_shape(p),
        _render_steer(p),
    ]
    return "\n\n".join(layers)


# ========================================================= site content (brief 08, ticket 64)
# A deep-dive run may read the SITE'S OWN published prose about a project - its deep-dive .mdx, its
# project-card .json, and any case .json - as PRIOR ART: the CURRENT PUBLISHED FRAMING and a VOICE
# REFERENCE, CLEARLY distinct from the git corpus (which is the ground truth). Those files are already
# harvested into repo_files under the site project's repo_id(s) (the [site_content].site_project); this
# loader pulls them out BY PATH and hands them to recon() and draft() labelled as prior art, never as
# source truth. recon() additionally reports whether a published dive already exists for a project and
# when it was last updated. NEVER raises: any missing config/table/row degrades to None (unmapped) or
# to absent content, so an UNMAPPED project runs normally with no site content and no error.

# The site's published deep dives, project cards, and case studies are the CURRENT published framing
# and a voice reference - NOT source truth. The size cap keeps this block from crowding out the
# ground-truth corpus (it is sized out of the same budget as the rest of the header).
_SITE_CONTENT_CAP = 12000

# Parses `date_updated: 2026-03-05` out of a deep-dive .mdx YAML frontmatter block. A ONE-FIELD reader
# on purpose - brief 09/ticket 65 owns full frontmatter/origin/visibility extraction; here we need only
# the last-updated date, so this deliberately is NOT a general MDX parser.
_FRONTMATTER_DATE_RE = re.compile(r"(?m)^date_updated:\s*(\d{4}-\d{2}-\d{2})\b")


def _dive_last_updated(content, updated_utc):
    """The published dive's last-updated value: the mdx frontmatter `date_updated` when present, else
    the repo_files harvest timestamp (`updated_utc`), else None. A tiny one-field frontmatter read, not
    a general parser; never raises."""
    if content:
        m = _FRONTMATTER_DATE_RE.search(content)
        if m:
            return m.group(1)
    return updated_utc or None


def _site_repo_ids(conn, site_project) -> list:
    """Non-excluded repo_ids for the configured site project, or [] on any failure (a missing repos
    table or an empty result). Mirrors report._project_repo_files' repo-resolution query."""
    if not site_project:
        return []
    try:
        rows = conn.execute(
            "SELECT repo_id FROM repos WHERE project_slug = ? AND is_excluded = 0",
            (site_project,),
        ).fetchall()
    except Exception:  # noqa: BLE001 - a missing repos table degrades to no site content
        return []
    return [r[0] for r in rows if r[0]]


def _site_file(conn, repo_ids, path) -> tuple:
    """(content, updated_utc) for the first repo_files row whose path matches `path` under any of the
    site repo_ids, or (None, None) when the path is not harvested. A mapped path with no matching row
    is ABSENT content, NOT an error. Never raises."""
    if not repo_ids or not path:
        return None, None
    placeholders = ",".join("?" for _ in repo_ids)
    try:
        row = conn.execute(
            "SELECT content, updated_utc FROM repo_files "
            f"WHERE path = ? AND repo_id IN ({placeholders}) LIMIT 1",
            (path, *repo_ids),
        ).fetchone()
    except Exception:  # noqa: BLE001 - a missing repo_files table degrades to absent content
        return None, None
    if row is None:
        return None, None
    return row[0], row[1]


def load_site_content(conn, slug, *, cfg=None) -> dict | None:
    """The site's own published prose about `slug` - its deep-dive .mdx, project-card .json, and any
    case .json - pulled out of repo_files as PRIOR ART for a deep dive, or None when the project is not
    mapped in the [site_content] config (an UNMAPPED project runs normally with NO site content).

    Config: `cfg` (a tomllib dict) is used as-is when given, else config.load() reads the repo-root
    worklog.toml (the injectable `cfg` lets tests supply a dict without touching disk). The mapping is
    the [site_content] table: a `site_project` scalar (the worklog slug whose repo hosts the files) plus
    a `projects` array-of-tables keyed on `project_slug`, each carrying `dive_mdx`, an optional
    `card_json`, and an optional `case_json` list.

    Returns {"dive": {"path","content","updated"} or None, "card": {...} or None,
    "cases": [ {...}, ... ], "published_dive": {"exists": bool, "updated": <date or ts>, "path": <path>}}.
    published_dive.exists is True ONLY when the dive_mdx path resolved to real harvested content; its
    `updated` is the frontmatter date_updated, else the harvest timestamp, else None.

    NEVER raises: a missing/unreadable config, a missing repos/repo_files table, or an unharvested path
    all degrade to None or to absent content - never an exception (an unmapped project must run normally
    with no site content and no error)."""
    try:
        cfg = cfg if cfg is not None else configmod.load()
    except Exception as e:  # noqa: BLE001 - an unreadable config is not an error here; no site content
        _log.warning("deep_dive: site content config load failed for %s: %s", slug, e)
        return None
    try:
        sc = cfg.get("site_content") if isinstance(cfg, dict) else None
        if not sc:
            return None
        site_project = sc.get("site_project")
        mapping = None
        for entry in sc.get("projects") or []:
            if isinstance(entry, dict) and entry.get("project_slug") == slug:
                mapping = entry
                break
        if mapping is None:
            return None

        repo_ids = _site_repo_ids(conn, site_project)

        dive_path = mapping.get("dive_mdx")
        dive = None
        if dive_path:
            content, updated = _site_file(conn, repo_ids, dive_path)
            if content is not None:
                dive = {"path": dive_path, "content": content, "updated": updated}

        card_path = mapping.get("card_json")
        card = None
        if card_path:
            content, updated = _site_file(conn, repo_ids, card_path)
            if content is not None:
                card = {"path": card_path, "content": content, "updated": updated}

        cases = []
        for cpath in mapping.get("case_json") or []:
            if not cpath:
                continue
            content, updated = _site_file(conn, repo_ids, cpath)
            if content is not None:
                cases.append({"path": cpath, "content": content, "updated": updated})

        published_dive = {
            "exists": dive is not None,
            "updated": _dive_last_updated(dive["content"], dive["updated"]) if dive else None,
            "path": dive_path,
        }
        return {"dive": dive, "card": card, "cases": cases, "published_dive": published_dive}
    except Exception as e:  # noqa: BLE001 - never raise; degrade to no site content
        _log.warning("deep_dive: site content load failed for %s: %s", slug, e)
        return None


def _site_content_block(site) -> str:
    """The labelled PRIOR-ART site-content block for the draft header, or "" when there is no site
    content. Renders the project's CURRENTLY PUBLISHED prose (deep-dive mdx, then project card, then any
    case studies) under a header that is VISIBLY DISTINCT from the ground-truth corpus label: this is
    the current published framing and a VOICE REFERENCE, NOT source truth, and a rewrite may contradict
    it ONLY where the newer corpus shows it is out of date. Bounded to _SITE_CONTENT_CAP chars total
    (with an explicit truncation note) so it never crowds out the actual corpus. Never raises."""
    if not site:
        return ""
    parts = []
    dive = site.get("dive") if isinstance(site, dict) else None
    if dive and dive.get("content"):
        parts.append("[published deep-dive mdx: " + (dive.get("path") or "") + "]\n" + dive["content"])
    card = site.get("card") if isinstance(site, dict) else None
    if card and card.get("content"):
        parts.append("[project card json: " + (card.get("path") or "") + "]\n" + card["content"])
    for case in (site.get("cases") if isinstance(site, dict) else None) or []:
        if isinstance(case, dict) and case.get("content"):
            parts.append("[case study json: " + (case.get("path") or "") + "]\n" + case["content"])
    if not parts:
        return ""
    body = "\n\n".join(parts)
    note = ""
    if len(body) > _SITE_CONTENT_CAP:
        body = body[:_SITE_CONTENT_CAP].rstrip()
        note = "\n\n(prior-art site content truncated to fit)"
    header = (
        "PRIOR ART - the site's CURRENTLY PUBLISHED prose about this project (its live deep-dive page, "
        "project card, and any case studies). This is the CURRENT PUBLISHED FRAMING and a VOICE "
        "REFERENCE, NOT source truth - the corpus below is the ground truth. Match its voice, but a "
        "rewrite may CONTRADICT this published text ONLY where the newer corpus shows it is out of "
        "date. Do NOT treat any claim here as a fact to reproduce unless the corpus also supports it.\n\n"
    )
    return header + body + note + "\n\n"


# ========================================================= seed backfill (brief 09, ticket 65)
# The origin stories are ALREADY written across the published deep dives; this backfill lifts them
# VERBATIM into deep_dive_seeds so the generator starts from real origins instead of asking the
# operator to retype what the site already says. PURE PYTHON: no model dispatch, no api-router - the
# seed is the one artifact that is never model-written, so we extract prose exactly (a raw-reading
# extracted origin is correct; a smoothed one is a fabrication).
#
# For each project MAPPED in [site_content] that has a harvested published dive, we take the ORIGIN
# section (the FIRST H2 '## ' section of the body, prose verbatim) and INFER the VISIBILITY from the
# dive's own '## Current Status' framing (conservative - anything ambiguous is left UNSET/None, never
# guessed). The written seed's updated_utc is STAMPED with the DIVE's own date (frontmatter
# date_updated, normalized to an ISO datetime), so a plain re-run writes the identical value and is
# idempotent, while a hand edit (the CLI stamps updated_utc=now(), which is strictly newer) is left
# untouched. When we WRITE over an older existing seed we PRESERVE its must_include/must_avoid: the
# backfill owns only origin_note + visibility + updated_utc. NEVER raises: a bad dive degrades and is
# recorded in the summary. No schema change, no model call, no dive edited.

# An H2 heading line ('## Foo'), NOT '### Foo' (the char after '##' must be a space/tab, so a deeper
# heading never matches). group(1) is the heading text; a bare '## ' with no text does not match.
_H2_LINE_RE = re.compile(r"##[ \t]+(\S.*)")

# A leading YAML frontmatter block: '---' ... '---' at the very top of the file. Stripped before the
# H2 scan so a frontmatter field can never be mistaken for a section (and the origin is the body's
# first real section, not the title).
_FRONTMATTER_BLOCK_RE = re.compile(r"(?s)\A\s*---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)")


def _strip_body(content) -> str:
    """The body of an mdx/md file with any leading YAML frontmatter block removed. When there is no
    well-formed frontmatter the text is returned unchanged. Never raises."""
    text = content or ""
    m = _FRONTMATTER_BLOCK_RE.match(text)
    if m:
        return text[m.end():]
    return text


def _first_h2_section(content) -> tuple:
    """(heading_text, body_prose) of the FIRST H2 ('## ') section of the file body, or (None, None)
    when the body has no H2 section. body_prose is the section's prose VERBATIM (trimmed), taken up to
    the next H2 - never a summary. Never raises. Used by the backfill as the FALLBACK when a dive has
    no explicit origin-titled heading: by site convention the first section IS the origin (titled
    variously - "The Premise", "The Problem", "The Origin")."""
    body = _strip_body(content)
    lines = body.splitlines()
    start = None
    heading = None
    for i, line in enumerate(lines):
        m = _H2_LINE_RE.match(line)
        if m:
            start = i
            heading = m.group(1).strip()
            break
    if start is None:
        return None, None
    collected = []
    for line in lines[start + 1:]:
        if _H2_LINE_RE.match(line):
            break
        collected.append(line)
    return heading, "\n".join(collected).strip()


# Recognized ORIGIN-section headings for the backfill. When a dive carries an EXPLICIT origin-titled
# section it OVERRIDES the first-H2 fallback - this is what stops a dive that opens with a hook before
# its origin from having the hook lifted. The match is deliberately generous on the word "origin" (so
# "Origin", "The Origin", "Origin Story", "Origin & Motivation" all hit) and otherwise an exact match
# against a small synonym set (case-insensitive, inner-whitespace-tolerant, a leading "the " ignored).
_ORIGIN_HEADINGS = (
    "origin", "origin story", "why", "why i built it", "why i built this", "why it exists",
    "how it started", "how it began", "the beginning", "backstory", "genesis", "the idea",
    "the spark", "where it came from",
)


def _origin_section(content) -> str | None:
    """The prose body of the dive's EXPLICIT origin-titled H2 section VERBATIM (trimmed), or None when
    the dive has no origin-titled heading.

    Targets the origin BY HEADING so that a dive which opens with a hook and puts its origin second
    still yields the origin (not the hook). Returns None when no heading indicates an origin, which
    lets the caller FALL BACK to the first H2 (the site convention: the first section is the origin,
    titled variously). A heading counts as the origin when its normalized form contains "origin" or,
    article-stripped, equals a known origin synonym (_ORIGIN_HEADINGS). Returns "" for an origin
    heading with an empty body. Never raises."""
    body = _strip_body(content)
    lines = body.splitlines()
    start = None
    for i, line in enumerate(lines):
        m = _H2_LINE_RE.match(line)
        if not m:
            continue
        norm = " ".join(m.group(1).strip().lower().split())
        stripped = norm[4:] if norm.startswith("the ") else norm
        if "origin" in norm or stripped in _ORIGIN_HEADINGS:
            start = i
            break
    if start is None:
        return None
    collected = []
    for line in lines[start + 1:]:
        if _H2_LINE_RE.match(line):
            break
        collected.append(line)
    return "\n".join(collected).strip()


def _section_body(content, title) -> str | None:
    """The prose body of the H2 section whose heading text is `title` (case-insensitive,
    inner-whitespace-tolerant), or None when there is no such section. Never raises."""
    body = _strip_body(content)
    lines = body.splitlines()
    want = " ".join((title or "").lower().split())
    start = None
    for i, line in enumerate(lines):
        m = _H2_LINE_RE.match(line)
        if m and " ".join(m.group(1).strip().lower().split()) == want:
            start = i
            break
    if start is None:
        return None
    collected = []
    for line in lines[start + 1:]:
        if _H2_LINE_RE.match(line):
            break
        collected.append(line)
    return "\n".join(collected).strip()


# Public prototype signals (a PUBLIC prototype / experiment / heavy-dev status). Matched only when the
# status is NOT private, so "Live at <url> ... in heavy dev" reads as public-prototype, not public-live.
_PROTOTYPE_SIGNALS = ("prototype", "proof of concept", "heavy dev")


def _infer_visibility(content):
    """Infer the visibility CLASS from the dive's OWN '## Current Status' framing, or None when there
    is no clear signal (the conservative default: an ambiguous or missing status is left UNSET, never
    guessed). CONSERVATIVE, small rule set, each branch justified:
      private + active            -> private-active   ("Private, active, and something I use every day")
      backlog                     -> backlog          ("In the backlog, but actively designed")
      (NOT private) + a prototype -> public-prototype ("Live at ... in heavy dev" - live but a prototype)
        / proof-of-concept / heavy-dev signal
      (NOT private) + 'live at'   -> public-live      (a clear live public URL, no prototype signal)
      otherwise                   -> None             (bare "Active.", "thought experiment", "memorial")
    No '## Current Status' section -> None. Never raises."""
    status = _section_body(content, "Current Status")
    if not status:
        return None
    text = " ".join(status.lower().split())
    if "private" in text and "active" in text:
        return "private-active"
    if "backlog" in text:
        return "backlog"
    if "private" not in text and any(sig in text for sig in _PROTOTYPE_SIGNALS):
        return "public-prototype"
    if "private" not in text and "live at" in text:
        return "public-live"
    return None


def _parse_dt(value):
    """Parse an ISO date or datetime string to a timezone-aware datetime (a date-only value -> midnight
    UTC; a naive datetime -> assumed UTC), or None when it cannot be parsed. Never raises."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _dive_date_stamp(dive_date, now_utc) -> str:
    """The seed's updated_utc stamp for a backfilled row: the DIVE's own date normalized to an ISO
    datetime string (a bare YYYY-MM-DD -> midnight UTC), else `now_utc` when the dive carries no date.
    Stable across re-runs (the dive date does not move), so a plain re-run stamps the identical value
    and the backfill is idempotent."""
    dt = _parse_dt(dive_date)
    if dt is not None:
        return dt.isoformat()
    return now_utc


def backfill_seeds_from_dives(conn, *, cfg=None, now_utc=None) -> dict:
    """Backfill deep_dive_seeds from the site's ALREADY-published deep dives. PURE PYTHON: no model
    dispatch, no api-router. For every project MAPPED in cfg['site_content']['projects'] that has a
    harvested published dive, extract the ORIGIN section (the origin-TITLED H2 when the dive has one,
    else the first H2 as the fallback; prose VERBATIM) and INFER the visibility from its '## Current
    Status' framing, then write a deep_dive_seeds row.

    Idempotent + never-overwrite: the written row's updated_utc is the DIVE's own date (normalized to
    an ISO datetime). If an existing seed's updated_utc is STRICTLY NEWER than that stamp (e.g. a hand
    edit the CLI stamped with now()), the seed is LEFT UNTOUCHED and counted as skipped. When we do
    write over an OLDER existing seed we PRESERVE its must_include/must_avoid (the backfill owns only
    origin_note + visibility + updated_utc); upsert_seed overwrites every column, so those are read off
    the existing row and passed through unchanged.

    NEVER raises: an unreadable config or a bad/edge dive degrades and is recorded in the summary
    rather than raising. Returns a summary dict:
      {"seeded": [...], "skipped_newer": [...], "no_origin": [...], "no_dive": [...],
       "visibility_unset": [...], "errors": [...]}
    - seeded: a seed was written (origin extracted); a subset also appears in visibility_unset.
    - skipped_newer: a newer (hand-edited) seed was left in place.
    - no_origin: a published dive with no extractable origin (no H2 section at all, or an empty one) -
      REPORTED, not guessed at, and no seed is written. An explicit origin-titled section, when present,
      overrides the first-H2 fallback so a hook-before-origin dive is not mislifted.
    - no_dive: mapped but no harvested published dive (the operator writes those by hand); neither
      seeded nor an error.
    - visibility_unset: seeded, but the visibility framing was ambiguous, so visibility is left None.
    - errors: a project whose backfill degraded on an unexpected error.
    """
    now_utc = now_utc or datetime.now(timezone.utc).isoformat()
    summary = {
        "seeded": [],
        "skipped_newer": [],
        "no_origin": [],
        "no_dive": [],
        "visibility_unset": [],
        "errors": [],
    }
    try:
        cfg = cfg if cfg is not None else configmod.load()
    except Exception as e:  # noqa: BLE001 - an unreadable config is not an error here; nothing to seed
        _log.warning("seed backfill: config load failed: %s", e)
        return summary

    sc = cfg.get("site_content") if isinstance(cfg, dict) else None
    if not sc:
        return summary

    for entry in sc.get("projects") or []:
        if not isinstance(entry, dict):
            continue
        slug = entry.get("project_slug")
        if not slug:
            continue
        try:
            site = load_site_content(conn, slug, cfg=cfg)
            published = (site or {}).get("published_dive") or {}
            dive = (site or {}).get("dive") or {}
            if not published.get("exists"):
                # Mapped but no harvested dive: the operator writes those by hand. Not an error.
                summary["no_dive"].append(slug)
                continue

            # Prefer an EXPLICIT origin-titled section; this overrides the first-H2 fallback so a dive
            # that opens with a hook before an origin heading yields the origin, not the hook. When the
            # dive has NO origin-titled heading, fall back to the first H2 (site convention: the first
            # section IS the origin, titled variously - "The Premise", "The Problem", "The Origin").
            origin = _origin_section(dive.get("content"))
            if origin is None:
                _heading, origin = _first_h2_section(dive.get("content"))
            if not origin:
                # No origin-titled section AND no first H2 (or an empty one): REPORTED, not guessed at.
                summary["no_origin"].append(slug)
                continue

            visibility = _infer_visibility(dive.get("content"))
            stamp = _dive_date_stamp(published.get("updated"), now_utc)

            existing = store.get_seed(conn, slug)
            if existing is not None:
                ex_dt = _parse_dt(existing.get("updated_utc"))
                stamp_dt = _parse_dt(stamp)
                # Skip ONLY when the existing seed is PROVABLY newer than the dive stamp. On a parse
                # failure we cannot prove it is strictly newer, so we fall through and write (a refresh
                # of origin/visibility only - must_include/must_avoid are preserved below regardless).
                if ex_dt is not None and stamp_dt is not None and ex_dt > stamp_dt:
                    summary["skipped_newer"].append(slug)
                    continue

            # Preserve the operator-owned steering columns when writing over an older seed: upsert_seed
            # sets EVERY column, so read them off the existing row and pass them through unchanged.
            must_include = existing.get("must_include") if existing else None
            must_avoid = existing.get("must_avoid") if existing else None

            store.upsert_seed(
                conn,
                slug,
                visibility=visibility,
                origin_note=origin,
                must_include=must_include,
                must_avoid=must_avoid,
                updated_utc=stamp,
            )
            summary["seeded"].append(slug)
            if visibility is None:
                summary["visibility_unset"].append(slug)
        except Exception as e:  # noqa: BLE001 - a bad/edge dive must degrade, never raise
            _log.warning("seed backfill: failed for %s: %s", slug, e)
            summary["errors"].append(slug)

    return summary


# ============================================================== recon-pass (brief 03, Plan A)
# recon() is the fast, cheap-dispatch structured read of one project. It reads the STORED baseline
# profile (query.project_profile / query.project / store.get_seed), NOT the repo and NOT
# report.build_slice, which is what makes it return in seconds. Two halves:
#   1. DETERMINISTIC (always produced, even with NO router): counts, profile_present, coverage,
#      visibility_guess, stack, a proposed section outline, origin_candidates, notable_activity,
#      and an explicit MISSING-things list (gaps). This half is what guarantees never-raises and
#      the router-down acceptance.
#   2. PROSE (optional, only when a router is configured/reachable): ONE cheap dispatch reading the
#      profile_md, fronted by report_cache exactly like generate_report, that returns a short
#      free-text positioning read. Any router/cache/parse failure degrades to the deterministic
#      half; the free text is kept verbatim (never parsed for structured JSON).
# Every recon writes ONE append-only deep_dives row (kind="recon") whose markdown column stores the
# JSON result, so brief 04 can rebuild the recon by id.

DEFAULT_RECON_TIMEOUT = 60.0
_RECON_MAX_TOKENS = 512

# The required deep-dive sections (mirrors _render_base's "Required sections"), annotated per the
# visibility_guess in _build_outline. Deterministic, so acceptance #1 (a populated outline) holds
# even with no router.
_BASE_OUTLINE = (
    ("Opening", "One paragraph hook: what the project is and why the reader should care."),
    ("Origin / Why", "The real origin story, with personal context."),
    ("What it does / What I built", "The substance of the work; scope varies by visibility."),
    ("Throughline", "One to three sentences tying this project to the larger body of work."),
    ("Current Status", "Where it stands today, told honestly."),
)

# Parses the language NAMES out of a profile_md "- **Languages:** X (12), Y (3)" bullet.
_LANGUAGES_LINE_RE = re.compile(r"^-\s*\*\*Languages:\*\*\s*(.+)$", re.M)
_LANG_COUNT_RE = re.compile(r"\s*\(\d+\)\s*$")


def _recon_system() -> str:
    """A small recon-tuned system string. Reads PROMPT_VERSION dynamically (so a bump is a visible,
    versioned event that also invalidates the response cache) and asks for FREE TEXT only - no
    structured JSON, exactly as report_agent keeps model output free text."""
    return (
        f"[deep-dive recon {PROMPT_VERSION}] You are doing a fast RECON read of ONE software "
        "project for a portfolio deep dive. Using ONLY the baseline profile text provided below, "
        "return TWO or THREE short sentences of FREE TEXT: a one-line positioning of what this "
        "project is and who it serves, then a note on what SHAPE the dive should take (which "
        "sections carry the weight, the likely origin angle, what to foreground). Ground every "
        "claim ONLY in the provided text - invent no features, numbers, technologies, or dates. "
        "Plain declarative sentences, no marketing language, no headings, no lists, no em-dashes. "
        "Return prose only."
    )


def _recon_user_content(facts_line: str, profile_md: str) -> str:
    """The user content for the recon dispatch: a one-line facts header + the profile_md text."""
    return "\n".join(
        [
            facts_line,
            "",
            "Baseline profile (ground the read ONLY in the text below):",
            "",
            profile_md or "(no baseline profile on file)",
        ]
    )


def _languages_from_profile_md(profile_md) -> list:
    """Language NAMES parsed out of a profile_md '- **Languages:** X (12), Y (3)' line (counts
    dropped). Empty when there is no such line."""
    out: list = []
    if not profile_md:
        return out
    m = _LANGUAGES_LINE_RE.search(profile_md)
    if not m:
        return out
    for chunk in m.group(1).split(","):
        name = _LANG_COUNT_RE.sub("", chunk.strip()).strip()
        if name:
            out.append(name)
    return out


def _stack_and_repo_ids(conn, slug, profile_md) -> tuple:
    """(deterministic language/tech list, non-excluded repo_ids). The stack is derived CHEAPLY -
    distinct non-excluded repos.primary_language (stored harvest data, NOT the repo, NOT
    build_slice) unioned with the languages parsed out of profile_md - deduped case-insensitively,
    first-seen order. Empty is allowed, but a project with a profile usually yields a non-empty
    list."""
    rows = conn.execute(
        "SELECT repo_id, primary_language FROM repos "
        "WHERE project_slug = ? AND is_excluded = 0 ORDER BY repo_id",
        (slug,),
    ).fetchall()
    repo_ids = [r[0] for r in rows if r[0]]
    stack: list = []
    seen: set = set()

    def _add(name) -> None:
        n = (name or "").strip()
        if n and n.lower() not in seen:
            seen.add(n.lower())
            stack.append(n)

    for r in rows:
        _add(r[1])
    for lang in _languages_from_profile_md(profile_md):
        _add(lang)
    return stack, repo_ids


def _pr_count(conn, repo_ids):
    """PR count for the project's non-excluded repos, or None when it is not readily available
    (no repos, or the github_prs read fails). A cheap stored-data read, not build_slice."""
    if not repo_ids:
        return None
    placeholders = ",".join("?" for _ in repo_ids)
    try:
        row = conn.execute(
            f"SELECT COUNT(*) FROM github_prs WHERE repo_id IN ({placeholders})",
            tuple(repo_ids),
        ).fetchone()
    except Exception:  # noqa: BLE001 - a PR count is best-effort; omit it rather than raise
        return None
    return row[0] if row is not None else None


def _build_outline(visibility_guess) -> list:
    """The proposed section outline as [{"title", "note"}, ...], deterministic and annotated per
    the visibility_guess (the seed's visibility). This is why acceptance #1 holds with no router."""
    vis = visibility_guess if visibility_guess in _VISIBILITIES else None
    outline: list = []
    for title, note in _BASE_OUTLINE:
        t, n = title, note
        if title.startswith("What it does"):
            if vis == "private-active":
                t = "What it does"
                n = "Functional only - no architecture, languages, frameworks, or platform targets."
            elif vis == "backlog":
                t = "The Idea"
                n = "Unbuilt - frame the personal need and why now; do not present it as shipped."
            elif vis == "public-prototype":
                n = "The substance, honest about prototype status - emphasize the insight, not polish."
        elif title == "Current Status":
            if vis == "private-active":
                n = "Frame as: private, active, and something I use every day."
            elif vis == "backlog":
                n = "Frame as: in the backlog, but actively designed."
        outline.append({"title": t, "note": n})
    return outline


def _origin_candidates(seed) -> list:
    """The seed's origin_note (excerpted) as a one-item list, else an empty list (which is itself
    a signalled gap - see _build_gaps)."""
    if not seed:
        return []
    note = (seed.get("origin_note") or "").strip()
    if not note:
        return []
    excerpt = note if len(note) <= 600 else note[:600].rstrip() + "..."
    return [excerpt]


def _notable_activity(proj) -> str:
    """A short deterministic activity note from query.project (most-recent bucket + totals)."""
    buckets = proj.get("buckets") or []
    if not buckets:
        return "No commit activity recorded for this project."
    total_commits = sum(b.get("commits", 0) for b in buckets)
    total_days = sum(b.get("active_days", 0) for b in buckets)
    last = buckets[-1]
    return (
        f"Most recent active bucket {last.get('bucket')}: {last.get('commits', 0)} commit(s); "
        f"{total_commits} commit(s) across {total_days} active day(s) overall."
    )


def _build_gaps(seed, profile_present, coverage, visibility_guess) -> list:
    """The explicit MISSING-things list. MUST name a missing origin outright when there is no seed
    (acceptance #2), plus the profile/coverage gaps (no baseline profile, README not found, no
    commit bodies, no manifests, no file snapshots) and a missing visibility."""
    gaps: list = []
    if seed is None:
        gaps.append("no origin story on file")
    elif not (seed.get("origin_note") or "").strip():
        gaps.append("seed present but no origin story (origin_note is empty)")
    if visibility_guess is None:
        gaps.append("no visibility set (no seed)")
    if not profile_present:
        gaps.append("no baseline profile")
    if coverage:
        if not coverage.get("readme_found"):
            gaps.append("README not found in the corpus")
        if not coverage.get("commit_bodies"):
            gaps.append("no commit message bodies")
        if not coverage.get("manifests_found"):
            gaps.append("no dependency manifests")
        if (coverage.get("file_source") or "none") == "none":
            gaps.append("no file snapshots (no mirror or ssh source)")
    return gaps


def _positioning_fallback(profile_md, display_name) -> str:
    """The deterministic positioning one-liner used when there is no prose: the first non-heading,
    non-bullet line of profile_md, else the display_name."""
    if profile_md:
        for line in profile_md.splitlines():
            s = line.strip()
            if not s or s[0] in "#-_*":
                continue
            return s
    return display_name or "A project in the portfolio."


def recon(
    conn,
    slug,
    *,
    params=None,
    fetch=None,
    apirouter_url=None,
    apirouter_key=None,
    tier=None,
    env_path=None,
    timeout: float = DEFAULT_RECON_TIMEOUT,
    no_cache: bool = False,
    now_utc=None,
    progress=None,
    cfg=None,
) -> dict:
    """A fast, cheap-dispatch structured read of ONE project for a deep dive (brief 03).

    Reads the STORED baseline profile (query.project_profile / query.project / store.get_seed),
    NOT the repo and NOT report.build_slice - that is what makes it return in seconds. Returns a
    dict with a DETERMINISTIC half (always produced): slug, display_name, prompt_version, counts
    (commits/active_days/tickets, plus prs when readily available), profile_present, coverage,
    visibility_guess, stack, outline, origin_candidates, notable_activity, gaps, positioning; plus,
    when a router is configured/reachable, an OPTIONAL prose positioning read (positioning is
    overwritten with the model's free text, else the deterministic fallback stays). Always writes
    ONE deep_dives row (kind="recon") and returns its id as dive_id.

    NEVER raises on a router/network/cache/parse failure (the whole prose path is wrapped and
    degrades to the deterministic half). An unknown slug is a programming error and raises a plain
    ValueError. `progress` is an optional one-string callback (no-op default). `no_cache` skips the
    cache READ (a fresh dispatch) but still writes the cache.
    """
    report_progress = progress or (lambda _m: None)
    p = _as_params(params) if params is not None else DeepDiveParams()

    # An unknown slug is a programming error, not a router error: fail loud with a plain ValueError.
    row = conn.execute(
        "SELECT display_name FROM projects WHERE project_slug = ?", (slug,)
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown project slug: {slug!r}")
    display_name = row[0] if row[0] else slug

    report_progress(f"recon: reading baseline for {slug}")

    # ------------------------------------------------------------ deterministic half (always)
    proj = query.project(conn, slug)
    prof = query.project_profile(conn, slug)
    seed = store.get_seed(conn, slug)

    profile_present = prof is not None
    profile_md = prof.get("profile_md") if prof else None
    coverage = prof.get("coverage") if prof else None

    stack, repo_ids = _stack_and_repo_ids(conn, slug, profile_md)

    buckets = proj.get("buckets") or []
    counts = {
        "commits": sum(b.get("commits", 0) for b in buckets),
        "active_days": sum(b.get("active_days", 0) for b in buckets),
        "tickets": len(proj.get("tickets") or []),
    }
    pr_count = _pr_count(conn, repo_ids)
    if pr_count is not None:
        counts["prs"] = pr_count

    visibility_guess = seed.get("visibility") if seed else None

    result = {
        "slug": slug,
        "display_name": display_name,
        "prompt_version": PROMPT_VERSION,
        "counts": counts,
        "profile_present": profile_present,
        "coverage": coverage,
        "visibility_guess": visibility_guess,
        "stack": stack,
        "outline": _build_outline(visibility_guess),
        "origin_candidates": _origin_candidates(seed),
        "notable_activity": _notable_activity(proj),
        "gaps": _build_gaps(seed, profile_present, coverage, visibility_guess),
        "positioning": _positioning_fallback(profile_md, display_name),
    }

    # Published-dive prior art (ticket 64): whether the site ALREADY publishes a deep dive for this
    # project and when it was last updated. load_site_content never raises, but wrap defensively so a
    # surprise still degrades to "no published dive" rather than failing the recon (never-raises).
    published_dive = {"exists": False, "updated": None, "path": None}
    try:
        site = load_site_content(conn, slug, cfg=cfg)
        if site and site.get("published_dive"):
            published_dive = site["published_dive"]
    except Exception as e:  # noqa: BLE001 - never raise; degrade to no published dive
        _log.warning("deep_dive: recon published-dive read failed for %s: %s", slug, e)
    result["published_dive"] = published_dive

    # ---------------------------------------- prose half (optional, cached, NEVER raises) -----
    # Copies generate_report's cached_dispatch shape: resolve router -> dispatch_enabled = bool(url);
    # if enabled, front _dispatch with report_cache (hit -> no api call; miss -> dispatch + store on
    # a non-None response). The whole block is wrapped so any router/cache/parse failure degrades to
    # the deterministic half, which is exactly the router-down acceptance.
    prose_produced = False
    try:
        url, key, resolved_tier = report_agent._resolve_router(
            apirouter_url, apirouter_key, tier, env_path
        )
        dispatch_enabled = bool(url)
        if dispatch_enabled and profile_md and profile_md.strip():
            report_progress("recon: dispatching positioning read")
            system = _recon_system()
            facts_line = (
                f"Project: {display_name} (slug: {slug}); "
                f"visibility guess: {visibility_guess or 'unknown'}"
            )
            user_content = _recon_user_content(facts_line, profile_md)
            try:
                ckey = report_agent._cache_key(system, user_content)
            except ValueError:  # un-encodable input - degrade to uncached (matches _dispatch)
                ckey = None
            prose = None
            if ckey is not None and not no_cache:
                prose = report_agent._cache_get(conn, ckey)
            if prose is None:
                prose = report_agent._dispatch(
                    system,
                    user_content,
                    url=url,
                    key=key,
                    tier=resolved_tier,
                    fetch=fetch,
                    timeout=timeout,
                    max_tokens=_RECON_MAX_TOKENS,
                )
                if ckey is not None and prose is not None:
                    report_agent._cache_put(conn, ckey, "recon", prose)
            if prose and prose.strip():
                result["positioning"] = prose.strip()
                prose_produced = True
    except Exception as e:  # noqa: BLE001 - router/cache/parse failure must degrade, never raise
        _log.warning("deep_dive: recon prose half failed for %s: %s", slug, e)

    # ------------------------------------------------------- record the dive row (kind="recon")
    # markdown stores json.dumps(result) (ASCII, sorted) BEFORE dive_id is known, so the row is
    # reconstructable by its own id (which IS the dive_id) for brief 04.
    created = now_utc or datetime.now(timezone.utc).isoformat()
    dive_id = store.insert_dive(
        conn,
        slug,
        created_utc=created,
        kind="recon",
        params_json=json.dumps(p.to_dict()),
        steer=p.steer,
        prompt_version=PROMPT_VERSION,
        corpus_fingerprint=profile.compute_fingerprint(conn, slug),
        markdown=json.dumps(result, sort_keys=True),
        narrated=1 if prose_produced else 0,
    )
    result["dive_id"] = dive_id
    return result


# ------------------------------------------------------- reuse a stored recon (brief, ticket 72)
# A recon is EXPENSIVE to re-run (a router dispatch) but CHEAP to reload: every recon() already
# writes its full JSON result into the deep_dives.markdown column (kind="recon"). rebuild_recon
# reconstructs that result dict from a stored row WITHOUT any dispatch, and load_recon pulls the
# LATEST stored recon for a project and stamps it with whether the corpus has MOVED since (so the
# operator can decide to re-use it as-is or refresh it). This is the "pull a stored recon and re-use
# it, or refresh if stale" path: reload is a plain read; refresh is just calling recon() again.


def rebuild_recon(row) -> dict | None:
    """Reconstruct a recon RESULT dict from a stored deep_dives row (kind="recon"), or None when the
    row carries no rebuildable recon.

    recon() writes json.dumps(result) into the markdown column BEFORE the row's id is known, so the
    stored JSON has every recon field EXCEPT dive_id/created_utc; those are read off the row here and
    stamped back on. Returns None for a missing row, a blank/malformed markdown, or a non-dict
    payload (a row that is not a recon result). PURE and NEVER raises - a bad row degrades to None,
    it is never fabricated."""
    if not row or not row.get("markdown"):
        return None
    try:
        result = json.loads(row["markdown"])
    except (ValueError, TypeError):
        return None
    if not isinstance(result, dict):
        return None
    result["dive_id"] = row.get("id")
    result["created_utc"] = row.get("created_utc")
    return result


def load_recon(conn, slug, *, current_fp=None) -> dict | None:
    """The LATEST stored recon for `slug`, reconstructed and stamped with staleness, or None when no
    recon has ever been stored (the operator has not reconned this project yet).

    Reads the newest kind="recon" row (store.latest_dive with a kinds filter), rebuilds its result
    (rebuild_recon), and adds two keys the fresh recon() result does not carry: `stored` (always
    True here - this came off disk, not a live dispatch) and `stale` (True when the corpus has MOVED
    since the recon was written, i.e. the row's stored corpus_fingerprint differs from the project's
    CURRENT one). `current_fp`, when supplied, is the project's already-computed current fingerprint
    (so a caller comparing many rows does not recompute it per call); otherwise store.dive_is_stale
    computes it. NEVER raises - a malformed stored row degrades to None."""
    row = store.latest_dive(conn, slug, kinds=("recon",))
    result = rebuild_recon(row)
    if result is None:
        return None
    stored_fp = row.get("corpus_fingerprint")
    if current_fp is not None:
        stale = True if not stored_fp else stored_fp != current_fp
    else:
        stale = store.dive_is_stale(conn, row)
    result["stored"] = True
    result["stale"] = stale
    return result


# ============================================================ draft + revise (brief 04, Plan A)
# draft() turns ONE project's FULL corpus (report.build_slice, single-project) plus its recon,
# seed, params, and steer into a deep dive. revise() turns an existing dive + a NEW steer into the
# next version WITHOUT touching the corpus at all (no build_slice), so "make it shorter" is one
# cheap dispatch rather than a full regeneration. Both share the recon() never-raises shape: the
# router is resolved, one dispatch is fronted by report_cache, and ANY router/cache/parse failure
# degrades to NO prose (markdown=None, narrated=0) and raises nothing. Both always append one
# deep_dives row (kind="draft" / "revision"); dispatch uses the configured generation tier.

# The standalone fallback read-timeout for a direct lint_and_repair() call (draft/revise resolve
# their own LENGTH-AWARE timeout via timeout_for and pass it down, so this only applies when
# lint_and_repair is called on its own). Kept in sync with the medium-length ceiling - a single
# source of truth - rather than the old flat 120s that cut long dives off mid-generation (ticket 73).
DEFAULT_DRAFT_TIMEOUT = LENGTH_SPECS[_DEFAULT_LENGTH]["timeout"]


def _cached_prose(
    conn,
    system,
    user_content,
    kind,
    *,
    apirouter_url,
    apirouter_key,
    tier,
    env_path,
    fetch,
    timeout,
    max_tokens,
    no_cache,
):
    """ONE api-router dispatch fronted by report_cache, in recon()'s never-raises shape.

    Resolves the router (report_agent._resolve_router); when no url resolves there is no dispatch
    and this returns None. On a cache HIT the cached text is replayed with NO api call; on a MISS a
    single _dispatch runs and a NON-None response is stored (a failed dispatch never poisons the
    cache). `no_cache` skips only the cache READ. Returns the stripped prose, or None when there is
    no router, an empty/whitespace response, or ANY router/cache/parse failure - the whole body is
    wrapped so it degrades to None and never raises (the router-down acceptance). Tier defaults to
    the startup configuration's generation_tier inside _resolve_router.
    """
    try:
        url, key, resolved_tier = report_agent._resolve_router(
            apirouter_url, apirouter_key, tier, env_path
        )
        if not url:
            return None
        try:
            ckey = report_agent._cache_key(system, user_content)
        except ValueError:  # un-encodable input (lone surrogate) - degrade to uncached
            ckey = None
        prose = None
        if ckey is not None and not no_cache:
            prose = report_agent._cache_get(conn, ckey)
        if prose is None:
            prose = report_agent._dispatch(
                system,
                user_content,
                url=url,
                key=key,
                tier=resolved_tier,
                fetch=fetch,
                timeout=timeout,
                max_tokens=max_tokens,
            )
            if ckey is not None and prose is not None:
                report_agent._cache_put(conn, ckey, kind, prose)
        if prose and prose.strip():
            return prose.strip()
        return None
    except Exception as e:  # noqa: BLE001 - router/cache/parse failure must degrade, never raise
        _log.warning("deep_dive: %s dispatch failed: %s", kind, e)
        return None


def _recon_context_block(conn, recon_id) -> str:
    """A COMPACT summary of a prior recon (kind="recon" dive) as draft context, or "" on any
    failure. store.get_dive(recon_id) + json.loads(markdown) rebuilds the recon result (brief 03
    stores the JSON in the markdown column); positioning, the proposed outline, and the gaps ride
    in labelled as a PRIOR recon (context, not ground truth - the corpus is ground truth). Never
    raises: a missing/malformed recon row degrades to no block."""
    try:
        row = store.get_dive(conn, recon_id)
        if row is None or not row.get("markdown"):
            return ""
        recon_result = json.loads(row["markdown"])
    except (ValueError, TypeError):  # bad id shape / non-JSON markdown - skip, do not fabricate
        return ""
    if not isinstance(recon_result, dict):
        return ""
    lines = ["Prior recon read (CONTEXT ONLY - the corpus below is the ground truth):"]
    positioning = (recon_result.get("positioning") or "").strip()
    if positioning:
        lines.append("Positioning: " + positioning)
    outline = recon_result.get("outline") or []
    if outline:
        lines.append("Proposed outline:")
        for sec in outline:
            if not isinstance(sec, dict):
                continue
            title = (sec.get("title") or "").strip()
            note = (sec.get("note") or "").strip()
            if title:
                lines.append(f"- {title}: {note}" if note else f"- {title}")
    gaps = recon_result.get("gaps") or []
    if gaps:
        lines.append("Known gaps (do NOT invent to fill these): " + "; ".join(str(g) for g in gaps))
    return "\n".join(lines) + "\n\n"


def _origin_block(seed) -> str:
    """The SEED origin line for the draft header. When the seed carries an origin_note, it rides in
    VERBATIM labelled as the ONLY admissible origin. When there is no seed (or an empty
    origin_note), an explicit instruction tells the model the origin is NOT on file and it must say
    so rather than invent one (acceptance: no-seed draft instructs no invention)."""
    origin_note = (seed.get("origin_note") or "").strip() if seed else ""
    if origin_note:
        return (
            "Origin (the ONLY admissible origin - use THIS, invent no other): "
            + origin_note
            + "\n\n"
        )
    return (
        "No origin story is on file for this project. Do NOT invent one - state plainly that the "
        "origin is not yet recorded.\n\n"
    )


def _build_draft_content(conn, slug, project, recon_id, budget, site=None) -> tuple:
    """Assemble the draft USER CONTENT, sizing the HEADER out of `budget` so it survives corpus
    truncation (mirrors report_agent._build_map_content). Order: SEED first (the only admissible
    origin, or the not-on-file instruction), then a compact metadata line, then the prior RECON
    summary (when recon_id is given), then the labelled PRIOR-ART site content (when the project is
    mapped in [site_content] - the current published framing + a voice reference, distinct from the
    corpus), then the budget-bounded CORPUS last under a ground-truth label. Returns
    (content <= budget chars, dropped_or_None, seed)."""
    seed = store.get_seed(conn, slug)
    origin_block = _origin_block(seed)

    name = project.get("display_name") or slug
    domain = project.get("domain") or "unspecified"
    status = project.get("status") or "unspecified"
    langs = ", ".join(project.get("languages") or []) or "unspecified"
    meta_line = (
        f"Project: {name} (cross-ref id: {slug})\n"
        f"Domain: {domain}; Status: {status}; Languages: {langs}\n\n"
    )

    recon_block = _recon_context_block(conn, recon_id) if recon_id is not None else ""

    # PRIOR ART (ticket 64): the site's currently published prose, AFTER the recon and BEFORE the
    # ground-truth corpus label, so it is visibly distinct from the corpus it must not be confused with.
    site_block = _site_content_block(site)

    corpus_label = "Corpus (ground the write-up ONLY in the text below):\n\n"

    header = origin_block + meta_line + recon_block + site_block + corpus_label
    corpus, dropped = report_agent._build_project_corpus(project, max(0, budget - len(header)))
    content = header + corpus
    return content[:budget], dropped, seed


# ================================================================= lint gate (brief 05, Plan A)
# Every generated dive is checked against the site's MECHANICAL content rules by PURE PYTHON before
# an operator ever sees it (lint), and a dive carrying any hard FAIL gets EXACTLY ONE automatic
# repair dispatch with the violations quoted back at the model (lint_and_repair). The rules stop
# being a checklist someone has to remember and become a gate. lint() is pure - no conn, no
# dispatch, no IO; lint_and_repair() adds the single cached repair dispatch, reusing _cached_prose.
# Violations are ALWAYS surfaced and the dive row is ALWAYS written: the gate never blocks a row and
# never drops a residual violation.
#
# A violation is {"rule": <slug>, "severity": "fail"|"warn", "text": <the offending snippet>}.
# Rule table (slug -> severity):
#   em-dash                -> fail  (an em-dash or en-dash anywhere)
#   zrt                    -> fail  (ZRT named as a standalone token)
#   banned-word            -> fail  (a marketing term from the _BANNED_WORDS set; one per term)
#   missing-throughline    -> fail  (no "## Throughline" H2 heading)
#   missing-current-status -> fail  (no "## Current Status" H2 heading)
#   private-stack-leak     -> fail  (a private-active dive naming a language/framework/repo count/
#                                    platform target; one per distinct leaked term)
#   unverified-number      -> warn  (a number in the prose that appears nowhere in the corpus text)
#
# facts is a dict the caller controls: {"corpus_text": str, "stack": list[str]}. corpus_text is the
# text the model was grounded in (used for the number check); stack is the project-specific tech
# terms for the private-leak check. draft builds it from the assembled corpus + the profile stack;
# revise from the parent markdown + an empty stack. Tests construct it directly.

_EM_DASH = chr(0x2014)
_EN_DASH = chr(0x2013)

# ZRT as a whole token: the \b keeps it from matching inside another word (e.g. "aZRTb").
_ZRT_RE = re.compile(r"\bZRT\b", re.I)

# A number token: an integer or decimal, optionally with thousands commas and/or a trailing %.
_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?%?")

# A repo-count leak: a digit or a spelled-out count (with at most one qualifier word) that quantifies
# "repo"/"repos". "5 repos", "several private repos", "a few repos".
_REPO_COUNT_RE = re.compile(
    r"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"dozen|dozens|several|multiple|numerous|a\s+few|a\s+handful\s+of)\s+"
    r"(?:\w+\s+){0,1}repos?\b",
    re.I,
)

# Common languages / frameworks / platforms a PRIVATE-active dive must never name. Matched
# CASE-SENSITIVELY (the canonical capitalized forms) so this FAIL rule does not misfire on the many
# lowercase English homographs ("go", "swift", "react", "spring", "express", "rust", "flask",
# "node", "rails", "dart"). Project-specific stack terms from facts["stack"] are matched case-
# insensitively on top of this set (they are distinctive by construction, so case does not matter).
_STACK_LEAK_TERMS = (
    "Python", "JavaScript", "TypeScript", "Swift", "Kotlin", "Java", "Go", "Rust",
    "Ruby", "Scala", "Elixir", "Dart", "C#", "C++", "PHP",
    "React", "Vue", "Angular", "Svelte", "FastAPI", "Django", "Flask", "Node",
    "Express", "Rails", "Spring", "Flutter", "SwiftUI", "Next.js", ".NET",
    "iOS", "Android", "Postgres", "PostgreSQL", "SQLite", "MySQL", "Redis",
    "MongoDB", "Docker", "Kubernetes",
)


def _banned_terms() -> list:
    """DERIVE the lint's banned-term set from _BANNED_WORDS - the SINGLE source of truth, a
    comma-joined string that also lands in the BASE layer - so the prompt copy and the gate can
    never drift. Split on comma, strip whitespace, and drop the surrounding double quotes on the
    one quoted phrase ("the future of")."""
    terms: list = []
    for chunk in _BANNED_WORDS.split(","):
        term = chunk.strip().strip('"').strip()
        if term:
            terms.append(term)
    return terms


# Computed once from _BANNED_WORDS at import: the two surfaces share one list, by construction.
_BANNED_TERMS = _banned_terms()


def _stack_term_pattern(term: str) -> str:
    """A regex matching `term` as a standalone token, using non-alphanumeric lookarounds instead of
    \\b so terms that begin or end in punctuation (C#, C++, Next.js, .NET) still get a clean
    boundary."""
    return r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])"


def _context(text: str, start: int, end: int, pad: int = 24) -> str:
    """A short surrounding snippet of `text` around [start, end), for a violation's `text`."""
    a = max(0, start - pad)
    b = min(len(text), end + pad)
    return text[a:b].strip()


def _has_heading(markdown: str, title: str) -> bool:
    """True when `markdown` contains an H2-or-deeper heading whose text is `title` (case- and
    inner-whitespace-tolerant), e.g. '## Throughline'. Requires the heading FORM (a line that starts
    with two or more hashes), not merely the words appearing in prose."""
    inner = r"[ \t]+".join(re.escape(w) for w in title.split())
    pat = r"(?im)^[ \t]{0,3}#{2,}[ \t]+" + inner + r"\b"
    return re.search(pat, markdown) is not None


def _stack_leaks(markdown: str, stack_terms):
    """Yield (snippet, dedupe_key) for every stack detail leaked in `markdown`: the static curated
    tech set (case-sensitive), the project-specific stack terms (case-insensitive), and a repo-count
    phrase. Used only for private-active dives."""
    for term in _STACK_LEAK_TERMS:
        m = re.search(_stack_term_pattern(term), markdown)
        if m:
            yield m.group(0), term.lower()
    for term in stack_terms or []:
        term = (term or "").strip()
        if not term:
            continue
        m = re.search(_stack_term_pattern(term), markdown, re.I)
        if m:
            yield m.group(0), term.lower()
    m = _REPO_COUNT_RE.search(markdown)
    if m:
        yield m.group(0).strip(), "repo-count"


def lint(markdown, params, facts=None) -> list:
    """Check ONE generated dive against the site's mechanical content rules. PURE PYTHON: no conn,
    no dispatch, no IO. Returns a list of violation dicts
    {"rule": <slug>, "severity": "fail"|"warn", "text": <offending snippet>}, empty when the dive is
    clean. See the section header for the rule table and the `facts` shape. A FAIL is a hard rule the
    site never breaks; a WARN is advisory (an unverified number) and never blocks. `facts` defaults
    to an empty read (no corpus, no stack)."""
    p = _as_params(params)
    md = markdown or ""
    facts = facts or {}
    violations: list = []

    # 1. em-dash / en-dash -> FAIL (one per dash character present, quoting its context).
    for ch in (_EM_DASH, _EN_DASH):
        idx = md.find(ch)
        if idx != -1:
            violations.append(
                {"rule": "em-dash", "severity": "fail", "text": _context(md, idx, idx + 1)}
            )

    # 2. ZRT named as a token -> FAIL.
    zm = _ZRT_RE.search(md)
    if zm:
        violations.append({"rule": "zrt", "severity": "fail", "text": zm.group(0)})

    # 3. banned marketing term(s) -> FAIL, one per DISTINCT term found. The term set is DERIVED from
    #    _BANNED_WORDS (the BASE-layer string) so the prompt copy and the gate cannot drift.
    for term in _BANNED_TERMS:
        if re.search(r"\b" + re.escape(term) + r"\b", md, re.I):
            violations.append({"rule": "banned-word", "severity": "fail", "text": term})

    # 4. required H2 sections -> FAIL when missing.
    if not _has_heading(md, "Throughline"):
        violations.append(
            {"rule": "missing-throughline", "severity": "fail", "text": "## Throughline"}
        )
    if not _has_heading(md, "Current Status"):
        violations.append(
            {"rule": "missing-current-status", "severity": "fail", "text": "## Current Status"}
        )

    # 5. private-active dive leaking a language / framework / repo count / platform target -> FAIL,
    #    one per DISTINCT leaked term (static set case-sensitive, project stack case-insensitive,
    #    plus a repo-count phrase). Only runs for private-active visibility.
    if p.visibility == "private-active":
        seen = set()
        for snippet, key in _stack_leaks(md, facts.get("stack")):
            if key not in seen:
                seen.add(key)
                violations.append(
                    {"rule": "private-stack-leak", "severity": "fail", "text": snippet}
                )

    # 6. digit-bearing claim whose value is nowhere in the corpus text -> WARN (never fail). Loose on
    #    purpose: a substring match against the comma-stripped corpus, so anything clearly present is
    #    not warned; a handful of false positives is acceptable for a warn.
    haystack = (facts.get("corpus_text") or "").replace(",", "")
    seen_nums = set()
    for m in _NUMBER_RE.finditer(md):
        norm = m.group(0).replace(",", "").rstrip("%")
        if not norm or not any(c.isdigit() for c in norm) or norm in seen_nums:
            continue
        seen_nums.add(norm)
        if norm not in haystack:
            violations.append(
                {"rule": "unverified-number", "severity": "warn", "text": m.group(0)}
            )

    return violations


def _repair_instruction(rule: str, text) -> str:
    """One quoted, rule-specific fix instruction for the repair prompt."""
    q = '"' + str(text).replace('"', "'") + '"'
    if rule == "em-dash":
        return (
            "- Replace every em-dash and en-dash with a spaced hyphen ( - ). Offending context: "
            + q
        )
    if rule == "zrt":
        return (
            "- Never name ZRT: replace it with an oblique reference such as 'a clinical diagnostics "
            "lab'. Offending text: " + q
        )
    if rule == "banned-word":
        return "- Remove the banned marketing term " + q + " and rephrase in plain language."
    if rule == "missing-throughline":
        return (
            "- Add the required '## Throughline' H2 section (one to three sentences tying this "
            "project to the larger body of work), near the end just before Current Status. Do NOT "
            "invent facts to fill it."
        )
    if rule == "missing-current-status":
        return (
            "- Add the required '## Current Status' H2 section, stating honestly where the project "
            "stands. Do NOT invent facts to fill it."
        )
    if rule == "private-stack-leak":
        return (
            "- This project is PRIVATE: remove the leaked implementation detail " + q + " and keep "
            "it functional, not architectural (no languages, frameworks, repo counts, or platform "
            "targets)."
        )
    return "- Fix the flagged issue: " + q


def _repair_system(fails) -> str:
    """The ONE repair-dispatch system prompt: fix EXACTLY the failing violations, changing nothing
    else and inventing nothing, with each failure quoted back at the model."""
    lines = [
        f"[deep-dive repair {PROMPT_VERSION}] The deep-dive draft that follows FAILED an automated "
        "content-rules check. Return a corrected version that fixes EXACTLY the violations listed "
        "below and nothing else. Do NOT change the meaning, do NOT invent or add content, facts, "
        "numbers, sections, or claims, and do NOT drop real substance beyond what a fix strictly "
        "requires. Keep the author's first-person voice. Output ONLY the corrected deep dive as "
        "Markdown - no preamble, no notes, no explanation.",
        "",
        "Violations to fix:",
    ]
    for v in fails:
        lines.append(_repair_instruction(v.get("rule", ""), v.get("text", "")))
    return "\n".join(lines)


def lint_and_repair(
    conn,
    markdown,
    params,
    facts,
    *,
    fetch=None,
    apirouter_url=None,
    apirouter_key=None,
    tier=None,
    env_path=None,
    timeout: float = DEFAULT_DRAFT_TIMEOUT,
    no_cache: bool = False,
    progress=None,
) -> tuple:
    """lint(markdown), and if any FAIL is present, dispatch EXACTLY ONE repair with the failing
    violations quoted back at the model. Returns (final_markdown, residual_violations, repaired).

    - No FAIL: returns (markdown, violations, False) - warns pass through unrepaired as residual.
    - Any FAIL: builds ONE repair dispatch (a system prompt that quotes the fails and instructs the
      model to fix only those, inventing nothing) and dispatches it ONCE through the cached path
      (_cached_prose, kind="repair"), with the current markdown as user content. If the dispatch
      returns prose, the repaired text is RE-LINTED and (repaired, re_lint, True) is returned - even
      if residual fails remain, there is NO second attempt. If the dispatch is unreachable / returns
      None (router down), returns (markdown, violations, False). Never raises, never loops.
    """
    report_progress = progress or (lambda _m: None)
    violations = lint(markdown, params, facts)
    fails = [v for v in violations if v.get("severity") == "fail"]
    if not fails:
        return markdown, violations, False

    report_progress("lint: repairing %d violation(s)" % len(fails))
    p = _as_params(params)
    repaired = _cached_prose(
        conn,
        _repair_system(fails),
        markdown or "",
        "repair",
        apirouter_url=apirouter_url,
        apirouter_key=apirouter_key,
        tier=tier,
        env_path=env_path,
        fetch=fetch,
        timeout=timeout,
        max_tokens=max_tokens_for(p),
        no_cache=no_cache,
    )
    if repaired is None:
        return markdown, violations, False
    return repaired, lint(repaired, params, facts), True


# ================================================================ mdx render (brief 06, Plan A)
# A finished dive is EMITTED either as plain Markdown (the body alone) or as an MDX file that drops
# straight into the site's content tree with VALID frontmatter, so the later export path (Plan D) has
# nothing left to decide. This is the ONE place the site's frontmatter contract is encoded, verified
# against the real deep-dive .mdx files (johnny-solarseed.mdx, tradetrack2.mdx):
#   - fixed fields: section = "Project Deep Dives", template = "longform";
#   - dates are UNQUOTED YYYY-MM-DD; string scalars are double-quoted;
#   - field order: title, description, section, nav_title, nav_order?, template, draft,
#     date_created, date_updated.
# String scalars are emitted with json.dumps(value): a JSON string is a valid YAML double-quoted flow
# scalar (it escapes embedded quotes/colons and is ASCII-safe because json defaults to ensure_ascii),
# so the block is guaranteed-valid YAML with NO PyYAML RUNTIME dependency (the hub is stdlib-first).
# nav_order is a bare int, OMITTED when unknown (never fabricated); draft a bare true/false; dates
# bare YYYY-MM-DD. A supplied nav_order that collides with existing_nav_orders is SURFACED as a
# nav-order-collision violation (same dict shape as lint), never silently reassigned or dropped.

_SECTION = "Project Deep Dives"
_TEMPLATE = "longform"
_DESC_LIMIT = 160


def _as_ymd(value, default: str) -> str:
    """Coerce a date value to a bare YYYY-MM-DD string. None -> `default`; a str is taken as-is (it
    is YYYY-MM-DD by contract, e.g. a preserved date_created or a caller-supplied now_date); a
    date/datetime is strftime'd. ASCII throughout."""
    if value is None:
        return default
    if isinstance(value, str):
        s = value.strip()
        return s or default
    try:
        return value.strftime("%Y-%m-%d")
    except AttributeError:
        return str(value)


def _first_body_paragraph(body) -> str:
    """The first contiguous run of prose lines in `body`, skipping leading blank lines, ATX headings,
    and MDX import/comment/JSX-only lines. Returns '' when the body carries no prose."""
    para: list = []
    for raw in (body or "").splitlines():
        line = raw.strip()
        is_break = (
            not line
            or line.startswith("#")
            or line.startswith("import ")
            or line.startswith("{/*")
            or line.startswith("<")
        )
        if is_break:
            if para:
                break
            continue
        para.append(line)
    return " ".join(para)


def _derive_description(body, limit: int = _DESC_LIMIT) -> str:
    """A one-line description derived from the dive: the first prose paragraph collapsed to a single
    line and truncated to ~`limit` chars at a word boundary. A truncation is marked with ASCII '...'
    - never an em-dash (the body is already linted, so this is the only text we introduce)."""
    text = re.sub(r"\s+", " ", _first_body_paragraph(body)).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    sp = cut.rfind(" ")
    if sp > 40:  # only honor a word boundary when it is not absurdly early
        cut = cut[:sp].rstrip()
    return cut + "..."


def render_dive(
    markdown,
    params,
    *,
    slug=None,
    display_name=None,
    title=None,
    description=None,
    nav_title=None,
    nav_order=None,
    draft=False,
    date_created=None,
    date_updated=None,
    existing_nav_orders=None,
    now_date=None,
) -> dict:
    """Render ONE dive as plain Markdown and (only when params.format == "mdx") as an MDX file with
    VALID site frontmatter. PURE: no conn, no dispatch, no IO. Returns
    {"markdown": <body, NO frontmatter>, "mdx": <str or None>, "violations": [...]}.

    - "markdown" is the linted body as-is (no frontmatter block).
    - "mdx" is a YAML frontmatter block ('---' ... '---') + a blank line + the body when the format
      is mdx; None for md (or any non-mdx format) - no frontmatter is emitted at all.

    Frontmatter fields are DERIVED DETERMINISTICALLY:
      title        - supplied `title`, else `display_name`, else `slug`.
      description  - supplied `description`, else the first prose paragraph of the body, one-lined
                     and truncated to ~160 chars (see _derive_description).
      section      - always "Project Deep Dives".
      nav_title    - supplied `nav_title`, else `display_name`, else the resolved title.
      nav_order    - the supplied int; OMITTED when None (an ordering is never fabricated).
      template     - always "longform".
      draft        - the bool, emitted as a bare true/false (always emitted, for a stable shape).
      date_created - preserved from `date_created` when supplied, else the run date.
      date_updated - ALWAYS the run date (`now_date` or today's UTC date), YYYY-MM-DD.

    The run date is `now_date` (str YYYY-MM-DD or a date/datetime) or today's UTC date. Every string
    scalar is emitted via json.dumps (valid, ASCII-safe YAML). When `nav_order` and
    `existing_nav_orders` are both supplied and the chosen nav_order is already allocated, a
    {"rule": "nav-order-collision", "severity": "fail", "text": ...} violation is appended and
    SURFACED (the number is still emitted; it is never silently reassigned). No em-dashes or
    en-dashes are ever introduced by the fields this function emits.
    """
    p = _as_params(params)
    body = markdown or ""
    violations: list = []
    result = {"markdown": body, "mdx": None, "violations": violations}

    # md (or anything not mdx): no frontmatter at all, mdx stays None.
    if p.format != "mdx":
        return result

    run_date = _as_ymd(now_date, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    created_date = _as_ymd(date_created, run_date)
    updated_date = run_date

    resolved_title = title or display_name or slug or "Untitled"
    resolved_desc = description if description is not None else _derive_description(body)
    if not resolved_desc:
        resolved_desc = resolved_title
    resolved_nav_title = nav_title or display_name or resolved_title

    # nav_order collision: SURFACE it, never silently reassign or drop the number.
    if nav_order is not None and existing_nav_orders is not None:
        if int(nav_order) in {int(n) for n in existing_nav_orders}:
            violations.append(
                {
                    "rule": "nav-order-collision",
                    "severity": "fail",
                    "text": f"nav_order {int(nav_order)} already allocated",
                }
            )

    # Hand-emit the frontmatter (no PyYAML runtime dep). json.dumps for every string scalar makes a
    # guaranteed-valid, ASCII-safe YAML double-quoted flow scalar; ints/bools/dates stay bare.
    lines = [
        "---",
        "title: " + json.dumps(resolved_title),
        "description: " + json.dumps(resolved_desc),
        "section: " + json.dumps(_SECTION),
        "nav_title: " + json.dumps(resolved_nav_title),
    ]
    if nav_order is not None:
        lines.append("nav_order: " + str(int(nav_order)))
    lines.append("template: " + json.dumps(_TEMPLATE))
    lines.append("draft: " + ("true" if draft else "false"))
    lines.append("date_created: " + created_date)
    lines.append("date_updated: " + updated_date)
    lines.append("---")

    frontmatter = "\n".join(lines)
    result["mdx"] = frontmatter + "\n\n" + body.lstrip("\n")
    return result


def _render_mdx_for_row(params, final_md, slug, display_name, created, lint_residual):
    """Shared draft/revise wiring for the mdx column. When params.format == "mdx" and there is prose,
    render the export-ready MDX from the FINAL body and MERGE any render violations into
    `lint_residual` IN PLACE (so they land in both lint_json and result["lint"]); returns the mdx
    string. Returns None when the format is not mdx or there is no prose. `created` is the row's
    created_utc (ISO); its date part becomes now_date so date_updated matches the row's date."""
    if params.format != "mdx" or not final_md:
        return None
    now_date = created[:10] if isinstance(created, str) else None
    rendered = render_dive(
        final_md,
        params,
        slug=slug,
        display_name=display_name,
        now_date=now_date,
    )
    if rendered["violations"]:
        lint_residual.extend(rendered["violations"])
    return rendered["mdx"]


def draft(
    conn,
    slug,
    params,
    steer,
    *,
    recon_id=None,
    since=None,
    until=None,
    mirrors_root=None,
    fetch=None,
    apirouter_url=None,
    apirouter_key=None,
    tier=None,
    env_path=None,
    timeout: float | None = None,
    max_tokens=None,
    project_char_budget=None,
    no_cache=False,
    now_utc=None,
    progress=None,
    cfg=None,
) -> dict:
    """Turn ONE project's full corpus + its recon, seed, params, and steer into a deep dive.

    `params` may be a DeepDiveParams or a partial-kwargs dict (normalized via _as_params); `steer`
    is applied onto it (params.steer = steer) so the steer rides into build_system_prompt's STEER
    layer AND thus into the cache key. Builds a SINGLE-project slice via
    report.build_slice(conn, since=since, until=until, projects=[slug], mirrors_root=mirrors_root)
    and takes the one project dict; an unknown slug surfaces build_slice's plain ValueError. The
    corpus budget is the FULL single-project pool, report_agent._scaled_project_budget(conn, 1)
    (the ~131072 cap, NOT the 8000 floor), unless project_char_budget overrides it. build_slice
    runs REGARDLESS of the router (it needs none).

    The USER CONTENT is SEED (the only admissible origin, or a not-on-file instruction) + metadata
    + prior RECON summary (when recon_id is given) + the budget-bounded CORPUS, with the header
    sized out of the budget. ONE dispatch (balanced by default), fronted by report_cache (kind="draft"), in
    the recon() never-raises shape: any router/cache/parse failure degrades to NO prose and raises
    nothing. Always appends one deep_dives row (kind="draft", parent_id=None). Returns at least
    {dive_id, slug, markdown, narrated, kind, dropped, router_configured} (dropped = the corpus-drop
    note or None; router_configured says whether a router URL resolved, so a no-prose outcome can be
    told apart from a missing router - see no_prose_message). `progress` is an optional one-string
    callback (no-op default) fired at the corpus + draft stages.

    `timeout` defaults to None -> the LENGTH-AWARE read-timeout (timeout_for(params): short 180 /
    medium 300 / long 600s), so a long dive is not cut off mid-generation (ticket 73). A caller may
    pin an explicit timeout to override it.
    """
    report_progress = progress or (lambda _m: None)
    p = _as_params(params) if params is not None else DeepDiveParams()
    p.steer = steer or ""
    # Length-aware read-timeout unless the caller pinned one: a long dive needs far more than the old
    # flat 120s (a real one took ~267s on the router - ticket 73). timeout_for reads p.length.
    if timeout is None:
        timeout = timeout_for(p)

    # Budget: the FULL single-project pool (n=1) -> the cap, NOT the 8000 floor (acceptance #1),
    # unless the caller pins an explicit project_char_budget.
    effective = (
        project_char_budget
        if project_char_budget is not None
        else report_agent._scaled_project_budget(conn, 1)
    )

    # The corpus is built REGARDLESS of the router (build_slice needs none). An unknown slug raises
    # build_slice's plain ValueError - a programming error, not a router problem.
    report_progress(f"building corpus for {slug}")
    slice_bundle = report.build_slice(
        conn, since=since, until=until, projects=[slug], mirrors_root=mirrors_root
    )
    project = (slice_bundle.get("projects") or [{}])[0]

    # Load the site's published prose about this project (None when unmapped) and thread it into the
    # header as a labelled PRIOR-ART block. load_site_content never raises.
    site = load_site_content(conn, slug, cfg=cfg)
    user_content, dropped, _seed = _build_draft_content(
        conn, slug, project, recon_id, effective, site
    )

    system = build_system_prompt(p)
    mt = max_tokens or max_tokens_for(p)

    # Whether a router URL resolves at all (same resolution _cached_prose does internally). This is
    # what lets a caller tell "no router configured" apart from "router configured but the dispatch
    # produced no prose" (a timeout or a mid-request error) when markdown comes back None (ticket 73).
    _url, _key, _tier = report_agent._resolve_router(apirouter_url, apirouter_key, tier, env_path)
    router_configured = bool(_url)

    report_progress(f"drafting {slug}")
    prose = _cached_prose(
        conn,
        system,
        user_content,
        "draft",
        apirouter_url=apirouter_url,
        apirouter_key=apirouter_key,
        tier=tier,
        env_path=env_path,
        fetch=fetch,
        timeout=timeout,
        max_tokens=mt,
        no_cache=no_cache,
    )

    # Lint the draft against the site's mechanical rules and, on any FAIL, dispatch exactly ONE
    # repair. When there is no prose (router down), lint is skipped entirely: lint_json stays NULL and
    # the caller-facing "lint" key is []. Residual violations are NEVER dropped and NEVER block the
    # row from being written; markdown stores the FINAL (possibly repaired) text.
    lint_residual: list = []
    final_md = prose
    if prose is not None:
        report_progress(f"linting {slug}")
        prof = query.project_profile(conn, slug)
        stack_terms, _repo_ids = _stack_and_repo_ids(
            conn, slug, prof.get("profile_md") if prof else None
        )
        facts = {"corpus_text": user_content, "stack": stack_terms}
        final_md, lint_residual, _repaired = lint_and_repair(
            conn,
            prose,
            p,
            facts,
            fetch=fetch,
            apirouter_url=apirouter_url,
            apirouter_key=apirouter_key,
            tier=tier,
            env_path=env_path,
            timeout=timeout,
            no_cache=no_cache,
            progress=progress,
        )

    created = now_utc or datetime.now(timezone.utc).isoformat()

    # When the caller asked for mdx and there is prose, render the export-ready MDX from the FINAL
    # (possibly repaired) body with deterministic frontmatter (title/nav_title from the display name,
    # description auto-derived, no nav_order, dated the row's created date). Any render violation
    # (e.g. a nav_order collision) merges into the residual lint list so it is stored AND surfaced.
    # For a non-mdx format the mdx column stays None; the markdown column is unchanged either way.
    mdx_out = _render_mdx_for_row(
        p, final_md, slug, project.get("display_name") or slug, created, lint_residual
    )

    dive_id = store.insert_dive(
        conn,
        slug,
        created_utc=created,
        kind="draft",
        parent_id=None,
        params_json=json.dumps(p.to_dict()),
        steer=p.steer,
        prompt_version=PROMPT_VERSION,
        corpus_fingerprint=profile.compute_fingerprint(conn, slug),
        markdown=final_md,
        mdx=mdx_out,
        lint_json=json.dumps(lint_residual) if prose is not None else None,
        narrated=1 if final_md else 0,
    )
    return {
        "dive_id": dive_id,
        "slug": slug,
        "markdown": final_md,
        "narrated": 1 if final_md else 0,
        "kind": "draft",
        "dropped": dropped.get("note") if dropped else None,
        "lint": lint_residual,
        "router_configured": router_configured,
    }


def revise(
    conn,
    dive_id,
    steer,
    *,
    params_overrides=None,
    fetch=None,
    apirouter_url=None,
    apirouter_key=None,
    tier=None,
    env_path=None,
    timeout: float | None = None,
    max_tokens=None,
    no_cache=False,
    now_utc=None,
    progress=None,
) -> dict:
    """Turn an existing dive + a NEW steer into the next version WITHOUT touching the corpus.

    Loads the parent via store.get_dive(dive_id) (plain ValueError if missing). Its project_slug is
    the slug; its params_json is the base params (params_overrides applied on top, then
    params.steer = steer). The USER CONTENT is the PARENT dive's markdown + the new steer and
    NOTHING ELSE - NO build_slice, NO corpus - so a revision is one cheap dispatch, not a full
    regeneration. ONE dispatch (balanced by default), fronted by report_cache (kind="revision"), in the same
    never-raises shape as draft. Appends one deep_dives row (kind="revision", parent_id=dive_id).
    Returns the same dict shape as draft (dropped is always None - no corpus; router_configured
    rides along, see no_prose_message). Never calls report.build_slice.

    `timeout` defaults to None -> the LENGTH-AWARE read-timeout (timeout_for(params)), the same as
    draft, so a revision of a long dive is not cut off mid-generation (ticket 73).
    """
    report_progress = progress or (lambda _m: None)
    parent = store.get_dive(conn, dive_id)
    if parent is None:
        raise ValueError(f"unknown dive id: {dive_id!r}")

    slug = parent["project_slug"]

    base = {}
    if parent.get("params_json"):
        try:
            loaded = json.loads(parent["params_json"])
            if isinstance(loaded, dict):
                base = loaded
        except (ValueError, TypeError):
            base = {}
    if params_overrides:
        base.update(params_overrides)
    p = _as_params(base)
    p.steer = steer or ""
    # Length-aware read-timeout unless the caller pinned one (same as draft - ticket 73).
    if timeout is None:
        timeout = timeout_for(p)

    parent_md = parent.get("markdown") or ""
    user_content = (
        "Here is the current deep dive. Revise it per the steer that follows.\n\n"
        + parent_md
        + "\n\nSteer: "
        + (steer or "")
    )

    system = build_system_prompt(p)
    mt = max_tokens or max_tokens_for(p)

    # Whether a router URL resolves at all - lets a no-prose revision be told apart from a missing
    # router (see draft / no_prose_message, ticket 73).
    _url, _key, _tier = report_agent._resolve_router(apirouter_url, apirouter_key, tier, env_path)
    router_configured = bool(_url)

    report_progress(f"revising dive {dive_id} ({slug})")
    prose = _cached_prose(
        conn,
        system,
        user_content,
        "revision",
        apirouter_url=apirouter_url,
        apirouter_key=apirouter_key,
        tier=tier,
        env_path=env_path,
        fetch=fetch,
        timeout=timeout,
        max_tokens=mt,
        no_cache=no_cache,
    )

    # Same lint gate as draft. A revision has no corpus, so the digit check grounds on the PARENT
    # markdown (a revision should not introduce numbers the parent lacked) and the stack is empty.
    lint_residual: list = []
    final_md = prose
    if prose is not None:
        report_progress(f"linting revision of {slug}")
        facts = {"corpus_text": parent_md, "stack": []}
        final_md, lint_residual, _repaired = lint_and_repair(
            conn,
            prose,
            p,
            facts,
            fetch=fetch,
            apirouter_url=apirouter_url,
            apirouter_key=apirouter_key,
            tier=tier,
            env_path=env_path,
            timeout=timeout,
            no_cache=no_cache,
            progress=progress,
        )

    created = now_utc or datetime.now(timezone.utc).isoformat()

    # Same mdx wiring as draft: render the export-ready MDX from the FINAL body when the format is
    # mdx, merging any render violation into the residual lint list. The display name is looked up
    # only when it is actually needed. Non-mdx leaves the mdx column None.
    display = slug
    if p.format == "mdx" and final_md:
        drow = conn.execute(
            "SELECT display_name FROM projects WHERE project_slug = ?", (slug,)
        ).fetchone()
        if drow and drow[0]:
            display = drow[0]
    mdx_out = _render_mdx_for_row(p, final_md, slug, display, created, lint_residual)

    new_id = store.insert_dive(
        conn,
        slug,
        created_utc=created,
        kind="revision",
        parent_id=dive_id,
        params_json=json.dumps(p.to_dict()),
        steer=p.steer,
        prompt_version=PROMPT_VERSION,
        corpus_fingerprint=profile.compute_fingerprint(conn, slug),
        markdown=final_md,
        mdx=mdx_out,
        lint_json=json.dumps(lint_residual) if prose is not None else None,
        narrated=1 if final_md else 0,
    )
    return {
        "dive_id": new_id,
        "slug": slug,
        "markdown": final_md,
        "narrated": 1 if final_md else 0,
        "kind": "revision",
        "dropped": None,
        "lint": lint_residual,
        "router_configured": router_configured,
    }
