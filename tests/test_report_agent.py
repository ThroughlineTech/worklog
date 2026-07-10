"""6.9 - report agent (worklog/report_agent.py generate_report).

Covers the map/reduce dispatch to the api-router smart tier with an injected fake `fetch` (no
network, like tests/test_narration.py): the map+reduce call structure, that every hard number
comes from the DETERMINISTIC slice and not the model, graceful degradation to the deterministic
document when the router raises / is unconfigured / narrate is off, and per-project corpus
budget-bounding with the dropped tail recorded.

The slice is built inline in build_slice's documented shape (headline, hours{by_month,
cumulative, by_project, rows, total}, timeline, cross_reference, projects[...corpus...]).
"""

import urllib.error

from worklog import report_agent


def _messages_reply(text):
    """A minimal Anthropic Messages-API response envelope (same as tests/test_narration.py)."""
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def _slice():
    """Two projects (Project Alpha / Project Beta) over Jan-Feb 2026 with real numbers + corpus."""
    return {
        "since": "2026-01-01",
        "until": "2026-06-18",
        "selection": {"group": None, "projects": None, "family": None, "resolved": ["pA", "pB"]},
        "headline": {"commits": 8, "active_days": 4, "hours": 42.0},
        "hours": {
            "since": "2026-01-01",
            "until": "2026-06-18",
            "rows": [
                {"month": "2026-01", "project_slug": "pA", "hours": 20.0},
                {"month": "2026-02", "project_slug": "pA", "hours": 10.0},
                {"month": "2026-02", "project_slug": "pB", "hours": 12.0},
            ],
            "by_month": [
                {"month": "2026-01", "hours": 20.0},
                {"month": "2026-02", "hours": 22.0},
            ],
            "by_project": [
                {"project_slug": "pA", "hours": 30.0},
                {"project_slug": "pB", "hours": 12.0},
            ],
            "total": 42.0,
            "cumulative": [
                {"month": "2026-01", "cumulative_hours": 20.0},
                {"month": "2026-02", "cumulative_hours": 42.0},
            ],
        },
        "timeline": [
            {"project_slug": "pA", "bucket": "2026-01-15", "commits": 3, "churn": 10},
            {"project_slug": "pA", "bucket": "2026-02-03", "commits": 2, "churn": 5},
            {"project_slug": "pB", "bucket": "2026-02-10", "commits": 3, "churn": 8},
        ],
        "cooccurrence": [],
        "cross_reference": [
            {"project_slug": "pA", "display_name": "Project Alpha", "status": "active",
             "domain": "tooling", "dirs": ["dan/alpha"], "hours": 30.0},
            {"project_slug": "pB", "display_name": "Project Beta", "status": "maintenance",
             "domain": "platform", "dirs": ["dan/beta"], "hours": 12.0},
        ],
        "projects": [
            {
                "project_slug": "pA", "display_name": "Project Alpha", "domain": "tooling",
                "status": "active", "family": "fam1", "description": "the alpha project",
                "hours": 30.0,
                "commits": [
                    {"sha": "a3", "authored_date_local": "2026-02-03",
                     "subject": "add sharing", "body": "sharing feature body"},
                    {"sha": "a2", "authored_date_local": "2026-01-16",
                     "subject": "wip", "body": "b2"},
                    {"sha": "a1", "authored_date_local": "2026-01-15",
                     "subject": "init", "body": "b1"},
                ],
                "repo_files": [
                    {"path": "README.md", "lang": "Markdown", "is_doc": 1,
                     "content": "alpha readme narrative"},
                    {"path": "pyproject.toml", "lang": "TOML", "is_doc": 0,
                     "content": "[project]\nname = 'alpha'"},
                ],
                "tickets": [], "prs": [], "issues": [], "tags": [],
                "machines": ["dev-windows"], "languages": ["Python"],
                "size": {"chars": 100, "est_tokens": 25},
            },
            {
                "project_slug": "pB", "display_name": "Project Beta", "domain": "platform",
                "status": "maintenance", "family": "fam1", "description": "the beta project",
                "hours": 12.0,
                "commits": [
                    {"sha": "b1", "authored_date_local": "2026-02-10",
                     "subject": "beta init", "body": "beta body"},
                ],
                "repo_files": [
                    {"path": "README.md", "lang": "Markdown", "is_doc": 1, "content": "beta readme"},
                ],
                "tickets": [], "prs": [], "issues": [], "tags": [],
                "machines": ["mac"], "languages": ["Swift"],
                "size": {"chars": 40, "est_tokens": 10},
            },
        ],
    }


def _reply_router(map_text, reduce_text):
    """A fake fetch that returns `reduce_text` for the REDUCE call, else `map_text`."""
    def fake_fetch(url, body, headers, timeout):
        content = body["messages"][0]["content"]
        if "DETERMINISTIC FIGURES" in content:
            return _messages_reply(reduce_text)
        return _messages_reply(map_text)
    return fake_fetch


# ------------------------------------------------------------- map + reduce structure


def test_map_reduce_structure_and_prose():
    calls = []

    def fake_fetch(url, body, headers, timeout):
        calls.append(body)
        content = body["messages"][0]["content"]
        if "DETERMINISTIC FIGURES" in content:
            return _messages_reply(
                "## Executive Summary\nStrong year.\n\n"
                "## Month-by-Month Timeline\nSteady progress.\n\n"
                "## Themes\nPython tooling."
            )
        who = "Alpha" if "Project Alpha" in content else "Beta"
        return _messages_reply(f"Deep dive prose about {who}.")

    out = report_agent.generate_report(
        _slice(), apirouter_url="http://router.local/v1/chat", apirouter_key="dash_test",
        fetch=fake_fetch,
    )

    assert out["narrated"] is True
    # 2 projects (MAP) + 1 REDUCE = 3 dispatches
    assert len(calls) == 3
    md = out["markdown"]
    # AI prose (both map deep dives + reduce exec summary) is stitched in
    assert "Deep dive prose about Alpha." in md
    assert "Deep dive prose about Beta." in md
    assert "Strong year." in md
    # reference-doc structure is present
    for heading in (
        "## Executive Summary", "## Effort and Hours",
        "## Month-by-Month Timeline", "## Per-Project Deep Dives", "## Cross-Reference Index",
    ):
        assert heading in md
    # every dispatch used the smart tier (report default), no raw model, x-api-key present
    for body in calls:
        assert body["tier"] == report_agent.DEFAULT_REPORT_TIER == "smart"
        assert "model" not in body
    # deterministic numbers survive alongside the prose
    assert "42.0" in md


# ------------------------------------------ hard numbers come from the slice, not the model


def test_hard_numbers_come_from_slice_not_model():
    # The model returns prose with WRONG numbers; the deterministic sections must ignore them.
    fetch = _reply_router(
        map_text="This took 9999 hours across 500 commits.",
        reduce_text="## Executive Summary\nWe logged 9999 hours.\n\n## Themes\nx",
    )
    out = report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=fetch)
    md = out["markdown"]
    # monthly totals table rows come straight from hours.by_month / .cumulative
    assert "| 2026-01 | 20.0 | 20.0 |" in md
    assert "| 2026-02 | 22.0 | 42.0 |" in md
    # cross-reference index hours come from the slice (Project Alpha == 30.0, not 9999)
    assert "| Project Alpha (pA) | dan/alpha | active | 30.0 | tooling |" in md
    assert "| Project Beta (pB) | dan/beta | maintenance | 12.0 | platform |" in md
    # per-project deep-dive one-liner carries the deterministic hours/commit/active-day counts
    assert "~30.0h (3 commits, 3 active days)" in md
    # the model's bogus 9999 never becomes a rendered figure in a table row
    assert "| 9999" not in md


# ----------------------------------------------------------------- graceful degradation


def test_degrades_when_fetch_raises():
    def boom(url, body, headers, timeout):
        raise urllib.error.URLError("connection refused")

    out = report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=boom)
    assert out["narrated"] is False
    md = out["markdown"]
    # no exception; deterministic numbers still present
    assert "## Effort and Hours" in md
    assert "## Cross-Reference Index" in md
    assert "42.0" in md
    assert "| Project Alpha (pA) | dan/alpha | active | 30.0 | tooling |" in md


def test_no_apirouter_url_returns_deterministic(tmp_path):
    env = tmp_path / ".env"
    env.write_text("LOCAL_TZ=America/Los_Angeles\n", encoding="utf-8")  # no APIROUTER_URL
    out = report_agent.generate_report(_slice(), env_path=str(env))  # narrate defaults True
    assert out["narrated"] is False
    md = out["markdown"]
    assert "## Effort and Hours" in md
    assert "| 2026-01 | 20.0 | 20.0 |" in md
    assert out["dropped"] == []


# ---------------------------------------------------- budget-bounding + dropped logged


def test_budget_bounds_content_and_records_dropped():
    big = "x" * 5000
    sl = _slice()
    sl["projects"][0]["repo_files"] = [
        {"path": f"f{i}.md", "lang": "Markdown", "is_doc": 1, "content": big} for i in range(5)
    ]
    sl["projects"][0]["commits"] = [
        {"sha": f"c{i}", "authored_date_local": "2026-02-01", "subject": "s", "body": big}
        for i in range(5)
    ]
    captured = {}

    def fake_fetch(url, body, headers, timeout):
        content = body["messages"][0]["content"]
        if "DETERMINISTIC FIGURES" in content:
            return _messages_reply("reduce prose")
        if "Project Alpha" in content:
            captured["pA"] = content
        return _messages_reply("map prose")

    budget = 2000
    out = report_agent.generate_report(
        sl, apirouter_url="http://x", fetch=fake_fetch, project_char_budget=budget,
    )
    # the dispatched user content for the over-budget project is capped to the budget
    assert "pA" in captured
    assert len(captured["pA"]) <= budget
    # the truncation is recorded (not silent): non-empty note + counted drops
    drops = {d["project_slug"]: d for d in out["dropped"]}
    assert "pA" in drops
    assert drops["pA"]["note"]
    assert drops["pA"]["dropped_files"] + drops["pA"]["dropped_commits"] > 0
    # the small project pB is under budget -> not recorded as dropped
    assert "pB" not in drops


# ----------------------------------------------------------------- narrate=False path


def test_narrate_false_never_dispatches():
    def explode(*a, **k):
        raise AssertionError("fetch must not be called when narrate=False")

    out = report_agent.generate_report(
        _slice(), narrate=False, apirouter_url="http://x", fetch=explode,
    )
    assert out["narrated"] is False
    md = out["markdown"]
    assert "## Effort and Hours" in md
    assert "| 2026-01 | 20.0 | 20.0 |" in md
    assert out["dropped"] == []


# ------------------------------------- render_deterministic is a standalone document


def test_render_deterministic_standalone():
    md = report_agent.render_deterministic(_slice())
    for heading in ("# Portfolio Report", "## Executive Summary", "## Effort and Hours",
                    "## Month-by-Month Timeline", "## Per-Project Deep Dives",
                    "## Cross-Reference Index"):
        assert heading in md
    assert "| Project Alpha (pA) | dan/alpha | active | 30.0 | tooling |" in md
