"""6.9 - report agent (worklog/report_agent.py generate_report).

Covers the map/reduce dispatch to the api-router balanced tier with an injected fake `fetch` (no
network, like tests/test_narration.py): the map+reduce call structure, that every hard number
comes from the DETERMINISTIC slice and not the model, graceful degradation to the deterministic
document when the router raises / is unconfigured / narrate is off, and per-project corpus
budget-bounding with the dropped tail recorded.

The slice is built inline in build_slice's documented shape (headline, hours{by_month,
cumulative, by_project, rows, total}, timeline, cross_reference, projects[...corpus...]).
"""

import urllib.error

from worklog import config
from worklog import db as dbmod
from worklog import report_agent
from worklog import store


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
    # every dispatch used the balanced tier (report default), no raw model, x-api-key present
    for body in calls:
        assert body["tier"] == config.ai_settings().generation_tier == "balanced"
        assert "model" not in body
    # deterministic numbers survive alongside the prose
    assert "42.0" in md


def test_generation_tier_uses_startup_config_and_explicit_override(tmp_path):
    settings_file = tmp_path / "worklog.toml"
    settings_file.write_text('[ai]\ngeneration_tier = "quick"\n', encoding="utf-8")
    config.configure_ai(settings_file)
    # Editing the file does not alter the running application's settings.
    settings_file.write_text('[ai]\ngeneration_tier = "smart"\n', encoding="utf-8")
    calls = []

    def fetch(url, body, headers, timeout):
        calls.append(body["tier"])
        return _messages_reply("Grounded prose.")

    report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=fetch)
    assert calls == ["quick", "quick", "quick"]
    calls.clear()
    report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=fetch, tier="balanced")
    assert calls == ["balanced", "balanced", "balanced"]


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


# ------------------------- ticket/PR/release corpus + build-noise filter (ticket 50, 7.2)


def test_is_build_noise_positive():
    # review-bot verdicts, the [implemented_at:] marker, and a synthetic verbatim build brief
    assert report_agent._is_build_noise("Reviewed: PASS")
    assert report_agent._is_build_noise("reviewed: rework - see findings")
    assert report_agent._is_build_noise("did the thing\n\n[implemented_at: 2026-07-10T12:00:00Z]")
    brief = (
        "## Scope\nWire the exporter.\n\n## Acceptance criteria\n- [ ] it works\n\n"
        "[implemented_at: 2026-07-11T09:00:00Z]\nReviewed: PASS\n"
    )
    assert report_agent._is_build_noise(brief)


def test_is_build_noise_negative():
    # a genuine human ticket description (resembling ticket 49's real body: ## Acceptance criteria
    # + - [ ] checklists) must be KEPT - structural markdown alone is never a noise signal
    human_ticket = (
        "Ticket 47's investigation found the hollow deep dives were starved by selection.\n\n"
        "## Acceptance criteria\n"
        "- [ ] classify_file excludes the agent-tooling dirs\n"
        "- [ ] docs rank by value within the doc tier\n"
    )
    assert not report_agent._is_build_noise(human_ticket)
    # a normal PR body and a human comment are kept
    assert not report_agent._is_build_noise("Adds the share button and link modal; fixes CI.")
    assert not report_agent._is_build_noise("Nice, this looks good. Shipping it.")
    # empty / whitespace / None is not noise (just yields no body)
    assert not report_agent._is_build_noise("")
    assert not report_agent._is_build_noise("   \n  ")
    assert not report_agent._is_build_noise(None)


def _corpus_project():
    """A project carrying files, commits, tickets (human + build-brief), a PR, and a release."""
    return {
        "project_slug": "pA", "display_name": "Project Alpha", "domain": "tooling",
        "status": "active", "languages": ["Python"],
        "repo_files": [
            {"path": "README.md", "lang": "Markdown", "is_doc": 1,
             "content": "alpha readme narrative"},
        ],
        "commits": [
            {"authored_date_local": "2026-02-03", "subject": "add sharing",
             "body": "sharing feature body"},
        ],
        "tickets": [
            {"id": "t1", "identifier": "ALPHA-1", "title": "Add sharing", "state": "Done",
             "description": "Users can share a saved view via a signed link.",
             "comments": [
                 {"at_utc": "2026-02-01", "actor": "dan", "body": "Started on this."},
                 {"at_utc": "2026-02-02", "actor": "build-bot", "body": "reviewed: pass"},
             ]},
            {"id": "t2", "identifier": "ALPHA-2", "title": "Wire the exporter", "state": "InReview",
             "description": "## Scope\nExporter.\n\n[implemented_at: 2026-02-05T10:00:00Z]\n"
                            "Reviewed: PASS",
             "comments": []},
        ],
        "prs": [
            {"number": 7, "title": "Sharing UI", "body": "Adds the share button and link modal.",
             "state": "merged"},
        ],
        "issues": [],
        "tags": [
            {"name": "v1.0", "is_release": 1, "release_name": "1.0 Sharing",
             "release_body": "First public release with saved-view sharing."},
            {"name": "internal", "is_release": 0, "release_name": None, "release_body": None},
        ],
    }


def test_corpus_includes_tickets_prs_releases_after_files_and_commits():
    content, dropped = report_agent._build_map_content(_corpus_project(), 20000)
    assert dropped is None
    # both ticket one-liners survive (identifier + state + title), even the build-brief ticket
    assert "[ticket ALPHA-1 (Done)] Add sharing" in content
    assert "[ticket ALPHA-2 (InReview)] Wire the exporter" in content
    # the human description, the human comment, the PR title, and the release body are present
    assert "Users can share a saved view via a signed link." in content
    assert "[comment dan] Started on this." in content
    assert "[PR #7 (merged)] Sharing UI" in content
    assert "First public release with saved-view sharing." in content
    # the build-brief body and the "reviewed: pass" bot comment are EXCLUDED
    assert "[implemented_at:" not in content
    assert "reviewed" not in content.lower()
    assert "Exporter." not in content  # brief body dropped; only ALPHA-2's one-liner survives
    # ordering: ticket/PR/release text lands AFTER the file and commit text
    assert content.index("[file: README.md") < content.index("[commit 2026-02-03]")
    assert content.index("[commit 2026-02-03]") < content.index("[ticket ALPHA-1")
    assert content.index("[ticket ALPHA-2") < content.index("[PR #7")
    assert content.index("[PR #7") < content.index("[release 1.0 Sharing]")


def test_dropped_counts_per_kind():
    # A tight budget that keeps the file + commit chunks but forces every ticket/PR/release to
    # drop from the tail; the returned dict carries all five per-kind counters.
    proj = {
        "project_slug": "pC",
        "repo_files": [{"path": "R.md", "lang": "md", "is_doc": 1, "content": "aaa"}],
        "commits": [{"authored_date_local": "2026-02-01", "subject": "c", "body": "bbb"}],
        "tickets": [
            {"id": "t1", "identifier": "C-1", "title": "one", "state": "Done",
             "description": "d" * 50, "comments": []},
            {"id": "t2", "identifier": "C-2", "title": "two", "state": "Done",
             "description": "e" * 50, "comments": []},
        ],
        "prs": [{"number": 1, "title": "pr one", "body": "f" * 50, "state": "open"}],
        "issues": [],
        "tags": [{"name": "v1", "is_release": 1, "release_name": "v1", "release_body": "g" * 50}],
    }
    corpus, dropped = report_agent._build_project_corpus(proj, 60)
    assert "[file: R.md" in corpus and "[commit 2026-02-01]" in corpus
    assert dropped is not None
    # the pre-existing keys survive (as 0 here) alongside the three new per-kind counters
    assert dropped["dropped_files"] == 0
    assert dropped["dropped_commits"] == 0
    assert dropped["dropped_tickets"] == 2
    assert dropped["dropped_prs"] == 1
    assert dropped["dropped_releases"] == 1
    assert "ticket(s)" in dropped["note"]
    assert "PR(s)" in dropped["note"]
    assert "release(s)" in dropped["note"]


# --------------------------------------------- evolution section in the corpus (ticket 53, 7.5)


def _evolution_section():
    """A build_slice-shaped evolution dict: changed docs, churn-by-area, windowed activity, and a
    bounded on-demand diff summary."""
    return {
        "changed_files": [
            {"repo_id": "r_e", "path": "README.md", "version_count": 2, "churn": 45},
            {"repo_id": "r_e", "path": "docs/design.md", "version_count": 1, "churn": 9},
        ],
        "diffs": [
            {"repo_id": "r_e", "path": "README.md", "kind": "diff",
             "summary": "@@ -1 +1 @@\n-# original\n+# rewritten", "reason": None},
        ],
        "churn_by_area_dir": [{"area": "(root)", "churn": 45}, {"area": "docs", "churn": 9}],
        "churn_by_area_lang": [{"area": "Markdown", "churn": 54}],
        "tickets_completed": [{"identifier": "PE-1", "title": "done in window",
                               "completed_utc": "2026-02-20T00:00:00+00:00"}],
        "prs_merged": [{"number": 10, "title": "merged in window",
                        "merged_utc": "2026-02-15T00:00:00+00:00"}],
        "tags_released": [{"name": "v1.0", "release_name": "Release 1.0",
                           "created_utc": "2026-02-18T00:00:00+00:00"}],
        "local_only": False,
    }


def test_evolution_chunk_appended_after_releases():
    proj = _corpus_project()
    proj["evolution"] = _evolution_section()
    corpus, dropped = report_agent._build_project_corpus(proj, 20000)
    assert dropped is None
    # the compact evolution summary is present, grounding a date-range "what changed" report
    assert "[evolution: changed in this period]" in corpus
    assert "Changed docs/manifests this period:" in corpus
    assert "- README.md (2 versions)" in corpus
    assert "Churn by area (dir): (root) (45), docs (9)" in corpus
    assert "Completed 1 ticket(s), merged 1 PR(s), released 1 tag(s) this period." in corpus
    assert "- ticket PE-1: done in window" in corpus
    assert "Diff of README.md (bounded):" in corpus and "+# rewritten" in corpus
    # ordering: the evolution chunk lands AFTER the release chunk
    assert corpus.index("[release 1.0 Sharing]") < corpus.index("[evolution:")


def test_evolution_chunk_dropped_when_over_budget():
    # a tight budget that keeps the file + commit chunks but forces the evolution tail to drop
    proj = {
        "project_slug": "pV",
        "repo_files": [{"path": "R.md", "lang": "md", "is_doc": 1, "content": "aaa"}],
        "commits": [{"authored_date_local": "2026-02-01", "subject": "c", "body": "bbb"}],
        "tickets": [], "prs": [], "issues": [], "tags": [],
        "evolution": {
            "changed_files": [{"repo_id": "r", "path": "README.md", "version_count": 3, "churn": 99}],
            "diffs": [], "churn_by_area_dir": [], "churn_by_area_lang": [],
            "tickets_completed": [], "prs_merged": [], "tags_released": [], "local_only": False,
        },
    }
    corpus, dropped = report_agent._build_project_corpus(proj, 40)
    assert "[file: R.md" in corpus
    assert "[evolution:" not in corpus            # the evolution chunk did not fit
    assert dropped is not None
    assert dropped["dropped_evolution"] == 1      # counted per kind
    assert "evolution section(s)" in dropped["note"]


def test_format_evolution_empty_when_nothing_changed():
    # an all-empty evolution section (no changes, no activity) yields no chunk at all
    empty = {"changed_files": [], "diffs": [], "churn_by_area_dir": [], "churn_by_area_lang": [],
             "tickets_completed": [], "prs_merged": [], "tags_released": [], "local_only": False}
    assert report_agent._format_evolution(empty) == ""
    assert report_agent._format_evolution(None) == ""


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


# --------------------------------------------------- response cache (ticket 45, migration 0006)
# generate_report(conn=...) fronts every map/reduce dispatch with the report_cache table,
# keyed by sha256(system + "\x00" + user content). The tests below prove the three ACs with
# dispatch-call counts: a repeat run hits (0 fetch calls, identical markdown), a corpus change
# misses (fetch called again), and a failed dispatch is never cached.


def _cache_db(tmp_path):
    """A migrated worklog db (so report_cache from 0006 exists), standard test pattern."""
    conn = dbmod.connect(tmp_path / "cache.db")
    dbmod.apply_migrations(conn)
    return conn


def _counting_fetch(calls):
    """The map/reduce fake from test_map_reduce_structure_and_prose, appending each body to
    `calls`; MAP prose varies with the corpus (v2 when it contains CHANGED) so an invalidated
    map's new prose also flows into (and re-keys) the REDUCE content."""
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
        version = "v2" if "CHANGED" in content else "v1"
        return _messages_reply(f"Deep dive prose about {who} ({version}).")
    return fake_fetch


def test_cache_repeat_run_makes_zero_calls_and_identical_markdown(tmp_path):
    # AC1 + AC3 hit-path: first narrated run dispatches 2 MAP + 1 REDUCE; an identical second
    # run replays all three from the cache (0 fetch calls) and produces identical markdown.
    conn = _cache_db(tmp_path)
    calls = []
    fetch = _counting_fetch(calls)

    out1 = report_agent.generate_report(
        _slice(), apirouter_url="http://x", fetch=fetch, conn=conn)
    assert len(calls) == 3  # 2 projects (MAP) + 1 REDUCE
    assert out1["narrated"] is True

    out2 = report_agent.generate_report(
        _slice(), apirouter_url="http://x", fetch=fetch, conn=conn)
    assert len(calls) == 3  # no new dispatches - all three were cache hits
    assert out2["markdown"] == out1["markdown"]
    assert out2["narrated"] is True  # replayed prose still counts as narrated
    # exactly the three responses are stored, tagged by kind
    kinds = sorted(r[0] for r in conn.execute("SELECT kind FROM report_cache"))
    assert kinds == ["map", "map", "reduce"]
    conn.close()


def test_cache_invalidates_when_corpus_changes(tmp_path):
    # AC2: mutating one project's corpus flips that MAP key (re-dispatched) and - because the
    # new map prose feeds the REDUCE content - the REDUCE key too; the untouched project's MAP
    # is still a hit. 3 first-run calls + 2 second-run calls, never a stale replay.
    conn = _cache_db(tmp_path)
    calls = []
    fetch = _counting_fetch(calls)

    report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=fetch, conn=conn)
    assert len(calls) == 3

    sl2 = _slice()
    sl2["projects"][0]["repo_files"][0]["content"] = "alpha readme narrative CHANGED"
    out2 = report_agent.generate_report(sl2, apirouter_url="http://x", fetch=fetch, conn=conn)
    assert len(calls) == 5  # pA MAP re-dispatched + REDUCE re-dispatched; pB MAP was a hit
    # the regenerated (not stale) Alpha prose is what lands in the report
    assert "Deep dive prose about Alpha (v2)." in out2["markdown"]
    assert "Deep dive prose about Beta (v1)." in out2["markdown"]
    conn.close()


def test_failed_dispatch_is_not_cached(tmp_path):
    # A router outage must not poison the cache: a run whose every fetch raises stores nothing,
    # so the next run dispatches again (and only then populates the cache).
    conn = _cache_db(tmp_path)
    boom_calls = []

    def boom(url, body, headers, timeout):
        boom_calls.append(body)
        raise urllib.error.URLError("connection refused")

    out1 = report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=boom, conn=conn)
    assert out1["narrated"] is False
    assert len(boom_calls) == 3
    assert conn.execute("SELECT COUNT(*) FROM report_cache").fetchone()[0] == 0

    calls = []
    out2 = report_agent.generate_report(
        _slice(), apirouter_url="http://x", fetch=_counting_fetch(calls), conn=conn)
    assert len(calls) == 3  # re-dispatched: nothing had been cached by the failed run
    assert out2["narrated"] is True
    conn.close()


def test_partial_success_caches_maps_and_retries_only_reduce(tmp_path):
    # MAPs succeed but the REDUCE fails: only the two map responses are cached, and the
    # next run replays them (2 hits) while re-dispatching exactly the missing REDUCE.
    conn = _cache_db(tmp_path)
    inner = _counting_fetch([])
    first_calls = []

    def reduce_fails(url, body, headers, timeout):
        first_calls.append(body)
        if "DETERMINISTIC FIGURES" in body["messages"][0]["content"]:
            raise urllib.error.URLError("router died at reduce time")
        return inner(url, body, headers, timeout)

    out1 = report_agent.generate_report(
        _slice(), apirouter_url="http://x", fetch=reduce_fails, conn=conn)
    assert len(first_calls) == 3 and out1["narrated"] is True  # maps landed, reduce did not
    assert sorted(r[0] for r in conn.execute("SELECT kind FROM report_cache")) == ["map", "map"]

    calls = []
    out2 = report_agent.generate_report(
        _slice(), apirouter_url="http://x", fetch=_counting_fetch(calls), conn=conn)
    assert len(calls) == 1  # ONLY the reduce re-dispatched; both maps were hits
    assert "DETERMINISTIC FIGURES" in calls[0]["messages"][0]["content"]
    assert sorted(r[0] for r in conn.execute("SELECT kind FROM report_cache")) \
        == ["map", "map", "reduce"]
    assert out2["narrated"] is True
    conn.close()


def test_conn_none_never_touches_cache(tmp_path):
    # conn=None is the pre-45 pure path: repeat runs re-dispatch every call, and the db the
    # test happens to have on disk is never read or written.
    conn = _cache_db(tmp_path)  # exists, but NOT passed to generate_report
    calls = []
    fetch = _counting_fetch(calls)
    out1 = report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=fetch)
    out2 = report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=fetch)
    assert len(calls) == 6  # no caching: 3 dispatches per run
    assert out2["markdown"] == out1["markdown"]
    assert conn.execute("SELECT COUNT(*) FROM report_cache").fetchone()[0] == 0
    conn.close()


def test_cache_degrades_without_table(tmp_path):
    # Never-raises discipline: a db that predates migration 0006 (no report_cache table) just
    # runs uncached - every run dispatches, nothing raises.
    conn = dbmod.connect(tmp_path / "old.db")  # no apply_migrations
    calls = []
    fetch = _counting_fetch(calls)
    out1 = report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=fetch, conn=conn)
    out2 = report_agent.generate_report(_slice(), apirouter_url="http://x", fetch=fetch, conn=conn)
    assert len(calls) == 6  # cache unavailable -> both runs dispatch all three calls
    assert out1["narrated"] is True and out2["narrated"] is True
    conn.close()


def test_cache_prune_keeps_newest_rows(tmp_path):
    # The size guard: _cache_put prunes to the newest max_rows (created_utc, rowid tiebreak),
    # so the oldest inserts fall out once the cap is exceeded.
    conn = _cache_db(tmp_path)
    for i in range(7):
        report_agent._cache_put(conn, f"k{i}", "map", f"response {i}", max_rows=5)
    kept = {r[0] for r in conn.execute("SELECT cache_key FROM report_cache")}
    assert kept == {"k2", "k3", "k4", "k5", "k6"}  # k0/k1 (oldest) pruned
    conn.close()


# ------------------------------------- selection-scaled char budget (ticket 49, migration 0007 n/a)
# The per-project MAP budget is config-driven and scaled by selection size: an explicit
# project_char_budget still wins (the tests above), else a conn scales a pool by len(projects),
# else the flat DEFAULT_PROJECT_CHAR_BUDGET. store.get_config is the generic config reader.


def _budget_db(tmp_path):
    conn = dbmod.connect(tmp_path / "budget.db")
    dbmod.apply_migrations(conn)
    return conn


def test_get_config_default_and_stored(tmp_path):
    conn = _budget_db(tmp_path)
    # absent key -> default (None, or an explicit fallback)
    assert store.get_config(conn, "report.char_budget_total") is None
    assert store.get_config(conn, "report.char_budget_total", "fallback") == "fallback"
    # present key -> the stored TEXT value
    conn.execute("INSERT INTO config(key, value) VALUES ('report.char_budget_total','99999')")
    conn.commit()
    assert store.get_config(conn, "report.char_budget_total") == "99999"
    conn.close()


def test_scaled_project_budget_scales_with_selection(tmp_path):
    conn = _budget_db(tmp_path)
    # n=1 -> the whole ~128 KB pool (capped); a large selection settles at the 8000 floor.
    assert report_agent._scaled_project_budget(conn, 1) == 131072
    assert report_agent._scaled_project_budget(conn, 17) == report_agent.DEFAULT_PROJECT_CHAR_BUDGET
    assert report_agent._scaled_project_budget(conn, 40) == report_agent.DEFAULT_PROJECT_CHAR_BUDGET
    # a mid-size selection lands between floor and cap (16 -> 131072//16 = 8192)
    assert report_agent._scaled_project_budget(conn, 16) == 8192
    conn.close()


def test_scaled_project_budget_honors_config_and_bad_values(tmp_path):
    conn = _budget_db(tmp_path)
    conn.executescript(
        "INSERT INTO config(key, value) VALUES "
        "('report.char_budget_total','40000'),"
        "('report.char_budget_min','5000'),"
        "('report.char_budget_max','30000');"
    )
    conn.commit()
    assert report_agent._scaled_project_budget(conn, 1) == 30000   # 40000 clamped to the 30000 cap
    assert report_agent._scaled_project_budget(conn, 10) == 5000   # 40000//10=4000, up to 5000 floor
    # a corrupt total falls back to the CODE default for that key (131072), cap/floor still applied
    conn.execute("UPDATE config SET value='not-an-int' WHERE key='report.char_budget_total'")
    conn.commit()
    assert report_agent._scaled_project_budget(conn, 1) == 30000
    conn.close()


def test_explicit_budget_overrides_scaling(tmp_path):
    # An explicit project_char_budget wins even when a conn is present (which would otherwise
    # scale to ~65 KB for n=2): the dispatched content is capped to the explicit 2000.
    conn = _cache_db(tmp_path)
    sl = _slice()
    big = "x" * 5000
    sl["projects"][0]["repo_files"] = [
        {"path": f"f{i}.md", "lang": "Markdown", "is_doc": 1, "content": big} for i in range(5)
    ]
    captured = {}

    def fake_fetch(url, body, headers, timeout):
        content = body["messages"][0]["content"]
        if "DETERMINISTIC FIGURES" in content:
            return _messages_reply("reduce prose")
        if "Project Alpha" in content:
            captured["pA"] = content
        return _messages_reply("map prose")

    report_agent.generate_report(
        sl, apirouter_url="http://x", fetch=fake_fetch, conn=conn, project_char_budget=2000,
    )
    assert "pA" in captured
    assert len(captured["pA"]) <= 2000
    conn.close()


def test_conn_scales_budget_when_no_explicit(tmp_path):
    # With a conn and NO explicit budget, the selection-scaled budget applies: a ~20 KB corpus
    # that the pre-ticket flat 8000 budget would have truncated now fits (n=2 -> ~65 KB), so
    # nothing is dropped and more than 8000 chars reach the model.
    conn = _cache_db(tmp_path)
    sl = _slice()
    big = "x" * 5000
    sl["projects"][0]["repo_files"] = [
        {"path": f"f{i}.md", "lang": "Markdown", "is_doc": 1, "content": big} for i in range(4)
    ]
    captured = {}

    def fake_fetch(url, body, headers, timeout):
        content = body["messages"][0]["content"]
        if "DETERMINISTIC FIGURES" in content:
            return _messages_reply("reduce prose")
        if "Project Alpha" in content:
            captured["pA"] = content
        return _messages_reply("map prose")

    out = report_agent.generate_report(
        sl, apirouter_url="http://x", fetch=fake_fetch, conn=conn,  # no explicit budget
    )
    drops = {d["project_slug"] for d in out["dropped"]}
    assert "pA" not in drops                 # scaled budget fits the ~20 KB corpus
    assert len(captured["pA"]) > 8000        # more than the old flat budget reached the model
    conn.close()
